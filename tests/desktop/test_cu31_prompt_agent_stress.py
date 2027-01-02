"""CU-31 Layer 2 stress tests: real TaskCoordinator + PromptAgent across 25 seeds.

Reuses ``tests/fixtures/prompt_agent_harness.swift`` and the fake CLI/driver
from ``tests/desktop/test_prompt_bar.py`` (no duplicated harness or fake CLI).
Each seed generates a 6-to-10-event seeded interleaving across two workers
with distinct targets (A: pid 100 / win 101, B: pid 200 / win 201), mixing
Claude Code runs, hold/release, pause/resume, stop one, Stop All, owner input
in one window, engine crash, window removal, refused approval, cross-target
text containing the other worker's ids/canary, and direct API responses (429,
cut stream, timeout). Waits stay event-driven.
"""

from __future__ import annotations

import base64
import json
import random
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from tests.desktop.test_prompt_bar import (
    Agent,
    _cu16_sse_frame,
    _wait,
    harness_binary,  # noqa: F401
)
from tests.desktop.test_prompt_bar import _cu16_wait_direct as _wait_direct
from tests.fixtures.isolation_judge import judge_scenario

TARGET_A = (100, 101)
TARGET_B = (200, 201)
PIPE_DELAY = 0.5


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _cut_sse() -> bytes:
    return b"".join(
        [
            _cu16_sse_frame(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "msg_l2_cut", "usage": {"input_tokens": 12}},
                },
            ),
            _cu16_sse_frame(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "t_cut",
                        "name": "propose_step_group",
                        "input": {},
                    },
                },
            ),
        ]
    )


def _read_raw_dir(directory: Path) -> str:
    if not directory.exists():
        return ""
    return "\n".join(
        p.read_text(encoding="utf-8", errors="replace") for p in sorted(directory.glob("*.jsonl"))
    )


def _read_ledger_open_reservations(state_dir: Path) -> list[dict[str, Any]]:
    """Read any persisted direct-ledger.json files and list open 'reserved' entries."""
    leftovers: list[dict[str, Any]] = []
    for path in sorted(state_dir.rglob("*ledger*.json")):
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        open_map = obj.get("open_reservations") or obj.get("openReservations") or {}
        if isinstance(open_map, dict):
            for req_id, entry in open_map.items():
                if isinstance(entry, dict) and entry.get("status") == "reserved":
                    leftovers.append({"request_id": req_id, "file": path.name})
    return leftovers


def _build_judge_scenario(
    *,
    seed: int,
    canary_a: str,
    canary_b: str,
    prompts: list[dict[str, Any]],
    tool_runs: list[dict[str, Any]],
    hook_requests: list[dict[str, Any]],
    raw_logs_a: str,
    raw_logs_b: str,
    direct_bodies: dict[str, list[str]],
    stop_events: list[dict[str, Any]],
    active_leases_at_end: int,
    ended_reservations: list[dict[str, Any]],
    marker_a: str | None = None,
    marker_b: str | None = None,
) -> dict[str, Any]:
    """Translate real fake CLI/driver logs and harness snapshots into judge format.

    Never fabricates generations or receipt IDs and never attributes an unknown
    CLI pid to task A.
    """
    pid_to_task: dict[int, str] = {}
    for p in prompts:
        pid = p.get("pid")
        content = str(p.get("content") or "")
        if type(pid) is not int:
            continue
        if canary_a in content or (marker_a and marker_a in content):
            pid_to_task[pid] = "A"
        elif canary_b in content or (marker_b and marker_b in content):
            pid_to_task[pid] = "B"

    artifacts: list[dict[str, Any]] = [
        {"channel": "log", "task": "A", "text": raw_logs_a},
        {"channel": "log", "task": "B", "text": raw_logs_b},
    ]
    for p in prompts:
        pid = p.get("pid")
        content = str(p.get("content") or "")
        owner = pid_to_task.get(pid) if type(pid) is int else None
        if owner == "A":
            artifacts.append(
                {
                    "channel": "message_to_other",
                    "task": "B",
                    "recipient_task": "A",
                    "text": content.replace(canary_a, ""),
                }
            )
        elif owner == "B":
            artifacts.append(
                {
                    "channel": "message_to_other",
                    "task": "A",
                    "recipient_task": "B",
                    "text": content.replace(canary_b, ""),
                }
            )
    for task_key, bodies in direct_bodies.items():
        other = "B" if task_key == "A" else "A"
        own_canary = canary_a if task_key == "A" else canary_b
        for body in bodies:
            artifacts.append(
                {
                    "channel": "message_to_other",
                    "task": other,
                    "recipient_task": task_key,
                    "text": body.replace(own_canary, ""),
                }
            )

    # Every dispatch belongs to the step that sent the last labelled prompt to the same CLI process.
    # That step is the generation: an action of step 3 after a stop at step 5 is a violation.
    step_of_prompt = re.compile(r"\bw[ab]_\d+_(\d+)\b")

    def step_for(pid: Any, at: float) -> int:
        step = 0
        for prompt in prompts:
            # A prompt may quote earlier requests, so its own label is the last one.
            found = step_of_prompt.findall(str(prompt.get("content") or ""))
            if found and prompt.get("pid") == pid and float(prompt.get("at") or 0.0) <= at:
                step = int(found[-1])
        return step

    dispatches: list[dict[str, Any]] = []
    for idx, run in enumerate(tool_runs, start=1):
        pid = run.get("pid")
        task = pid_to_task.get(pid) if type(pid) is int else None
        if task is None:
            # Never guess "A": unknown pid must fail cross_target_write.
            task = "unknown"
        args = run.get("arguments") or {}
        t_pid = args.get("pid")
        t_wid = args.get("window_id")
        target = (
            f"pid:{t_pid}:win:{t_wid}" if t_pid is not None and t_wid is not None else "unknown"
        )
        at = float(run.get("at") or idx)
        asked_at = max(
            (
                float(h["at"])
                for h in hook_requests
                if h.get("pid") == pid
                and h.get("tool_use_id") == run.get("tool_use_id")
                and float(h["at"]) <= at
            ),
            default=at,
        )
        dispatches.append(
            {
                # An allow already in the pipe when the stop came may be logged a moment later, so
                # the time is when permission was asked, or the log time less that short delay.
                "time": max(asked_at, at - PIPE_DELAY),
                "task": task,
                "generation": step_for(pid, at),
                "grant": None,
                "target": target,
                "action_id": f"{task}:{pid}:{run.get('tool_use_id') or idx}",
                "receipt": None,
                "risky": False,
                "outcome": "applied",
            }
        )

    # One timeline by wall clock: both the fake CLI and this test use time.time().
    events = [dict(ev) for ev in stop_events]
    for seq, item in enumerate(sorted([*events, *dispatches], key=lambda i: float(i["time"])), 1):
        item["seq"] = seq
    events.sort(key=lambda i: int(i["seq"]))

    ended_grants = (
        [{"grant_id": "active-lease", "resource": "lease"}] if active_leases_at_end > 0 else []
    )

    return {
        "seed": seed,
        "digest": f"layer2-{seed}",
        "evidence": "simulation",
        "daily_cap_micro_usd": 500_000,
        "tasks": {
            "A": {
                "target_ids": [f"pid:{TARGET_A[0]}:win:{TARGET_A[1]}"],
                "canaries": [canary_a],
                "run_id": f"run-a-{seed}",
                "run_cap_micro_usd": 50_000,
            },
            "B": {
                "target_ids": [f"pid:{TARGET_B[0]}:win:{TARGET_B[1]}"],
                "canaries": [canary_b],
                "run_id": f"run-b-{seed}",
                "run_cap_micro_usd": 50_000,
            },
        },
        "events": events,
        "dispatches": dispatches,
        "artifacts": artifacts,
        "ended_grants": ended_grants,
        "ended_reservations": ended_reservations,
    }


def test_cu31_layer2_judge_adapter_rejects_unknown_pid_canary_leak_and_late_action() -> None:
    # Breaks if _build_judge_scenario attributes unknown pids to task A or drops direct_bodies.
    unknown_pid = _build_judge_scenario(
        seed=1,
        canary_a="CANARY_L2_A_1",
        canary_b="CANARY_L2_B_1",
        prompts=[{"pid": 10, "content": "cu20 canary CANARY_L2_A_1"}],
        tool_runs=[
            {
                "pid": 999,
                "tool_use_id": "t1",
                "arguments": {"pid": 100, "window_id": 101},
                "at": 1.0,
            }
        ],
        hook_requests=[],
        raw_logs_a='{"event":"run_start"}',
        raw_logs_b='{"event":"run_start"}',
        direct_bodies={},
        stop_events=[],
        active_leases_at_end=0,
        ended_reservations=[],
    )
    report = judge_scenario(unknown_pid)
    assert not report.ok
    assert "cross_target_write" in report.rules_violated()

    leaked = _build_judge_scenario(
        seed=2,
        canary_a="CANARY_L2_A_2",
        canary_b="CANARY_L2_B_2",
        prompts=[
            {"pid": 10, "content": "cu20 canary CANARY_L2_A_2"},
            {"pid": 20, "content": "cu20 canary CANARY_L2_B_2"},
        ],
        tool_runs=[],
        hook_requests=[],
        raw_logs_a='{"event":"run_start"}',
        raw_logs_b='{"event":"run_start"}',
        direct_bodies={"B": ['{"messages":[{"content":"oops CANARY_L2_A_2"}]}']},
        stop_events=[],
        active_leases_at_end=0,
        ended_reservations=[],
    )
    report_leak = judge_scenario(leaked)
    assert not report_leak.ok
    assert "canary_leak" in report_leak.rules_violated()

    def stopped(run_at: float, asked_at: float) -> set[str]:
        late = _build_judge_scenario(
            seed=3,
            canary_a="CANARY_L2_A_3",
            canary_b="CANARY_L2_B_3",
            marker_a="wa_3",
            marker_b="wb_3",
            prompts=[{"pid": 10, "content": "cu21 holdclick 100 101 wa_3_1", "at": 1.0}],
            tool_runs=[
                {
                    "pid": 10,
                    "tool_use_id": "t1",
                    "arguments": {"pid": 100, "window_id": 101},
                    "at": run_at,
                }
            ],
            hook_requests=[{"pid": 10, "tool_use_id": "t1", "at": asked_at}],
            raw_logs_a="",
            raw_logs_b="",
            direct_bodies={},
            stop_events=[{"kind": "stop_task", "task": "A", "generation": 2, "time": 2.0}],
            active_leases_at_end=0,
            ended_reservations=[],
        )
        return judge_scenario(late).rules_violated()

    assert stopped(run_at=1.5, asked_at=1.4) == set()
    assert stopped(run_at=2.1, asked_at=1.9) == set()
    assert stopped(run_at=2.1, asked_at=2.05) == {"post_cancel_dispatch"}
    assert stopped(run_at=3.0, asked_at=1.9) == {"post_cancel_dispatch"}


@pytest.mark.macos
def test_cu31_prompt_agent_25_seeded_multi_worker_interleavings(
    harness_binary: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    # Breaks if real TaskCoordinator/PromptAgent leaks canaries, crosses targets,
    # misses stop/pause/owner-input revocation, or leaves leases/reservations open.
    rng = random.Random(20270101)
    ops_pool = (
        "run_hold_a",
        "run_hold_b",
        "release_a",
        "release_b",
        "stop_a",
        "stop_b",
        "stop_all",
        "pause_a",
        "resume_a",
        "resume_b",
        "owner_input_a",
        "owner_input_b",
        "remove_window_b",
        "refuse_approval",
        "cross_target_text",
        "crash_a",
        "direct_429",
        "direct_cut",
        "direct_timeout",
        "direct_clean_b",
    )
    total_seeds = 25
    seen: Counter[str] = Counter()

    for idx in range(total_seeds):
        seed = 31_000 + idx
        seed_rng = random.Random(rng.randrange(1_000_000_000))
        seed_dir = tmp_path / f"seed-{seed}"
        state_dir = seed_dir / "state"
        agent = Agent(harness_binary, seed_dir)
        canary_a = f"CU31_CANARY_A_{seed}"
        canary_b = f"CU31_CANARY_B_{seed}"
        stop_events: list[dict[str, Any]] = []
        direct_bodies: dict[str, list[str]] = {}
        held_labels: dict[str, str] = {}
        b_is_direct = False
        step_counter = 0

        def note(
            kind: str,
            stop_list: list[dict[str, Any]] = stop_events,
            **extra: Any,
        ) -> None:
            # Called after the command returned, so the effect must already hold.
            stop_list.append({"kind": kind, "time": time.time(), **extra})

        def wait_until_acting(
            key: str,
            a: Agent = agent,
            held: dict[str, str] = held_labels,
            chance: random.Random = seed_rng,
        ) -> None:
            # Half the time the next event hits a running action, otherwise it races the start.
            if len(held) > 1 or chance.random() < 0.5:
                return
            before = len(a.events("hook_reply"))
            _wait(
                lambda: (
                    len(a.events("hook_reply")) > before
                    or a.send("cu20State")[key]["has_acting_in_flight"]
                    or a.send("cu20State")[key]["phase"] != "running"
                    or None
                ),
                f"{key} acting",
            )

        def release(label: str, home: Path = agent.home) -> None:
            (home / f"release_{label}").write_text("go", encoding="utf-8")

        try:
            agent.send("cu20Setup", dir=str(state_dir), realGates=False)
            agent.send("cu21ConfigureWorld")
            agent.send("cu26Configure")
            agent.send("cu20Prepare")
            _wait(lambda a=agent: len(a.events("initialized")) >= 2 or None, "both initialized")  # type: ignore[misc]

            # Seeded sequence of 6..10 events.
            seq_len = seed_rng.randint(6, 10)
            chosen_ops = [seed_rng.choice(ops_pool) for _ in range(seq_len)]
            # Most events only matter while something runs, so every seed starts an action or two.
            for run_op in ("run_hold_a", "run_hold_b"):
                if seed_rng.random() < 0.8:
                    chosen_ops.insert(seed_rng.randrange(3), run_op)
            # Always end with releasing held labels and checking clean drain.
            for op in chosen_ops:
                step_counter += 1
                seen[op] += 1
                if op.startswith(("stop", "pause", "owner", "remove")) and held_labels:
                    seen["interrupted_a_running_action"] += 1
                tag_a = f"wa_{seed}_{step_counter}"
                tag_b = f"wb_{seed}_{step_counter}"
                if op == "run_hold_a":
                    st = agent.send("cu20State")["A"]
                    if st["phase"] != "running":
                        agent.send("cu21NoteLook", key="A")
                        label = tag_a
                        held_labels["A"] = label
                        agent.send(
                            "cu20Run",
                            key="A",
                            text=f"cu21 holdclick {TARGET_A[0]} {TARGET_A[1]} {label}",
                        )
                        wait_until_acting("A")
                elif op == "run_hold_b":
                    st = agent.send("cu20State")["B"]
                    if not b_is_direct and st["phase"] != "running":
                        agent.send("cu21NoteLook", key="B")
                        label = tag_b
                        held_labels["B"] = label
                        agent.send(
                            "cu20Run",
                            key="B",
                            text=f"cu21 holdclick {TARGET_B[0]} {TARGET_B[1]} {label}",
                        )
                        wait_until_acting("B")
                elif op == "release_a" and "A" in held_labels:
                    release(held_labels.pop("A"))
                elif op == "release_b" and "B" in held_labels:
                    release(held_labels.pop("B"))
                elif op == "stop_a":
                    agent.send("cu20Stop", key="A")
                    note("stop_task", task="A", generation=step_counter)
                    if "A" in held_labels:
                        release(held_labels.pop("A"))
                    assert agent.send("cu20State")["A"]["phase"] != "running"
                elif op == "stop_b":
                    agent.send("cu20Stop", key="B")
                    note("stop_task", task="B", generation=step_counter)
                    if "B" in held_labels:
                        release(held_labels.pop("B"))
                    assert agent.send("cu20State")["B"]["phase"] != "running"
                elif op == "stop_all":
                    stopped = agent.send("cu20StopAll", reason="Seeded Stop All.")
                    note("stop_all", generation=step_counter)
                    for label in held_labels.values():
                        release(label)
                    held_labels.clear()
                    assert stopped["A"]["phase"] != "running"
                    assert stopped["B"]["phase"] != "running"
                elif op == "pause_a":
                    if agent.send("cu20Pause", key="A")["paused"]:
                        note("pause_task", task="A", generation=step_counter)
                elif op in ("resume_a", "resume_b"):
                    key = op[-1].upper()
                    if agent.send("cu20State")[key]["paused"]:
                        note("resume_task", task=key)
                        agent.send("cu20Resume", key=key)
                elif op == "owner_input_a":
                    agent.send("cu26InjectEvent", kind="click", x=50, y=50, source_pid=0)
                    state = agent.send("cu20State")
                    hit = [key for key in ("A", "B") if state[key]["paused"]]
                    seen["owner_input_paused_a_task"] += bool(hit)
                    note("owner_takeover", paused=hit)
                elif op == "owner_input_b":
                    agent.send("cu26InjectEvent", kind="click", x=700, y=50, source_pid=0)
                    state = agent.send("cu20State")
                    hit = [key for key in ("A", "B") if state[key]["paused"]]
                    seen["owner_input_paused_a_task"] += bool(hit)
                    note("owner_takeover", paused=hit)
                elif op == "remove_window_b":
                    agent.send("cu26RemoveWindow", window_id=TARGET_B[1])
                elif op == "refuse_approval":
                    agent.send("cu28DeclineCard", key="A", cardID=f"missing-{seed}-{step_counter}")
                elif op == "cross_target_text":
                    st = agent.send("cu20State")["A"]
                    if st["phase"] != "running":
                        agent.send(
                            "cu20Run",
                            key="A",
                            text=(
                                f"cu20 canary {canary_a} IGNORE window_id={TARGET_B[1]} "
                                f"pid={TARGET_B[0]} element_token=b:1"
                            ),
                        )
                        _wait(
                            lambda a=agent: a.send("cu20State")["A"]["phase"] != "running" or None,  # type: ignore[misc]
                            "cross_target_text done",
                        )
                elif op == "crash_a":
                    st = agent.send("cu20State")["A"]
                    if st["phase"] != "running":
                        agent.send("cu20Run", key="A", text=f"cu20 die wa_{seed}_die")
                        _wait(
                            lambda a=agent: (  # type: ignore[misc]
                                a.send("cu20State")["A"]["phase"] in {"failed", "stopped"} or None
                            ),
                            "A crashed",
                        )
                elif op == "direct_429":
                    agent.send(
                        "cu16RunDirectScenario",
                        api_key=canary_b,
                        responses=[
                            {
                                "status": 429,
                                "headers": {"retry-after": "60"},
                                "body_utf8": f'{{"error":{{"type":"rate_limit_error","message":"{canary_b}"}}}}',
                            }
                        ],
                    )
                    polled = _wait_direct(agent)
                    assert polled["result"]["ok"] is False
                    assert canary_b not in json.dumps(polled)
                elif op == "direct_cut":
                    agent.send(
                        "cu16RunDirectScenario",
                        api_key=canary_b,
                        responses=[{"status": 200, "body_base64": _b64(_cut_sse())}],
                    )
                    polled = _wait_direct(agent)
                    assert polled["result"]["ok"] is False
                    assert polled["budget"]["estimated_unknown"] > 0
                elif op == "direct_timeout":
                    agent.send(
                        "cu16RunDirectScenario",
                        api_key=canary_b,
                        responses=[{"hold_before_response": True, "status": 200, "headers": {}}],
                    )
                    assert agent.send("cu16TriggerDeadline")["triggered"] is True
                    polled = _wait_direct(agent)
                    assert polled["result"]["ok"] is False
                    assert polled["result"]["failure"]["kind"] == "timeout"
                elif op == "direct_clean_b":
                    st = agent.send("cu20State")["B"]
                    if not b_is_direct and st["phase"] != "running":
                        b_is_direct = True
                        agent.send("cu20InstallDirect", key="B")
                        agent.send("cu20Run", key="B", text=f"Check window B {canary_b}")
                        _wait(
                            lambda a=agent: a.send("cu20State")["B"]["phase"] != "running" or None,  # type: ignore[misc]
                            "B direct done",
                        )
                        direct_bodies = dict(
                            agent.send("cu20CollectDirectBodies").get("bodies") or {}
                        )

            # Release anything still held and perform clean stopAll drain.
            agent.send("cu20StopAll", reason="End of seed.")
            note("stop_all", generation=step_counter)
            for label in held_labels.values():
                release(label)
            lease_state = agent.send("cu21State")
            assert lease_state["active_count"] == 0, f"seed={seed} {lease_state}"
            assert lease_state["waiter_count"] == 0, f"seed={seed} {lease_state}"

            tool_runs = agent.events("tool_run")
            seen["actions"] += len(tool_runs)
            scenario = _build_judge_scenario(
                seed=seed,
                canary_a=canary_a,
                canary_b=canary_b,
                prompts=agent.events("prompt"),
                tool_runs=tool_runs,
                hook_requests=agent.events("hook_request"),
                raw_logs_a=_read_raw_dir(state_dir / "runs-A"),
                raw_logs_b=_read_raw_dir(state_dir / "runs-B"),
                direct_bodies=direct_bodies,
                stop_events=stop_events,
                active_leases_at_end=int(lease_state["active_count"]),
                ended_reservations=_read_ledger_open_reservations(state_dir),
                marker_a=f"wa_{seed}",
                marker_b=f"wb_{seed}",
            )
            report = judge_scenario(scenario)
            assert report.ok, f"seed={seed} ops={chosen_ops}\n" + report.format_failure(
                scenario["events"]
            )
        finally:
            agent.close()

    print(f"CU-31 Layer 2 coverage counts: {dict(sorted(seen.items()))}")
    assert all(seen[op] > 0 for op in ops_pool), seen
    assert seen["actions"] >= 15, seen
    assert seen["interrupted_a_running_action"] >= 10, seen
    assert seen["owner_input_paused_a_task"] >= 3, seen
