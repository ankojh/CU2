"""CU-31 disabled-path baseline tests (single worker, every new feature off).

Compares full normalized ordered lists of driver calls, prompts, hook replies,
and run-log events for one worker with all new CU-20..CU-30 features off, both
clean and with disabled-feature faults injected (owner input, stale lease mark,
approval decline for another worker, split planner, background capability).

Until ``tests/fixtures/cu31_single_worker_baseline.json`` is recorded from a
real macOS run with ``CU31_UPDATE_BASELINE=1``, the baseline comparison test
skips explicitly instead of claiming a match against hand-written fields.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest
from tests.desktop.test_prompt_bar import (
    Agent,
    _wait,
    harness_binary,  # noqa: F401
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BASELINE_PATH = REPO_ROOT / "tests" / "fixtures" / "cu31_single_worker_baseline.json"
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)

FORBIDDEN_LOG_EVENTS = (
    "task_split",
    "owner_takeover",
    "task_control",
    "lease",
    "background_check",
)


def _load_baseline() -> dict[str, Any]:
    return dict(json.loads(BASELINE_PATH.read_text(encoding="utf-8")))


_DROP_KEYS = frozenset(
    {
        "at",
        "ts",
        "time",
        "run",
        "started_at",
        "gate_at",
        "exact_command_at",
        "duration",
        "duration_ms",
    }
)
# Kept as present or missing, because only the clock value changes between runs.
_CLOCK_KEYS = frozenset(
    {"request_start", "first_byte", "first_dispatch", "first_valid_tool", "first_verified_result"}
)


def _normalize_value(value: Any, *, temp_prefix: str) -> Any:
    """Strip nondeterministic ids, timestamps, and temp paths, but keep target pids."""
    if isinstance(value, str):
        return _UUID_RE.sub("<UUID>", value.replace(temp_prefix, "<TMP>"))
    if isinstance(value, list):
        return [_normalize_value(item, temp_prefix=temp_prefix) for item in value]
    if isinstance(value, dict):
        return {
            k: "<TIME>"
            if k in _CLOCK_KEYS and v is not None
            else _normalize_value(v, temp_prefix=temp_prefix)
            for k, v in sorted(value.items())
            if k not in _DROP_KEYS
        }
    return value


def _fake_cli_events(agent: Agent, name: str, temp_prefix: str) -> list[Any]:
    # The top-level pid is the fake CLI process; a pid inside the arguments is the target.
    rows = [{k: v for k, v in row.items() if k != "pid"} for row in agent.events(name)]
    return [_normalize_value(row, temp_prefix=temp_prefix) for row in rows]


def _capture_single_worker_run(
    agent: Agent,
    run_dir: Path,
    command_text: str,
    *,
    inject_disabled_feature_faults: bool,
) -> dict[str, Any]:
    setup = agent.send("cu20Setup", dir=str(run_dir), single=True)
    assert setup["ok"] is True
    agent.send("cu20Prepare")
    _wait(lambda: len(agent.events("initialized")) >= 1 or None, "single worker initialized")

    if inject_disabled_feature_faults:
        # Exercise every disabled multi-worker feature surface; none may alter single-worker behavior.
        agent.send("cu21NoteLook", key="A")
        agent.send("cu26Configure")
        agent.send("cu26InjectEvent", kind="click", x=50, y=50, source_pid=0)
        agent.send("cu26BumpWindowRevision", pid=100, window_id=101, start=1000)
        agent.send("cu26InjectFault", fault="permission_lost")
        agent.send("cu28DeclineCard", key="B", cardID="bogus-card-other-worker")
        agent.send(
            "cu27Configure",
            plan={
                "version": 1,
                "goals": [
                    {
                        "id": "a",
                        "request": "read Notes",
                        "effect": "read",
                        "targets": [{"app": "Notes"}],
                        "produces": [],
                        "needs": [],
                    },
                    {
                        "id": "b",
                        "request": "read Mail",
                        "effect": "read",
                        "targets": [{"app": "Mail"}],
                        "produces": [],
                        "needs": [],
                    },
                ],
            },
            targets={
                "Notes": {"processKey": "notes", "isKnown": True},
                "Mail": {"processKey": "mail", "isKnown": True},
            },
        )
        agent.send("cu20PermitOp", op="issue", key="B", pid=200, window_id=201)

    agent.send("cu20Run", key="A", text=command_text)
    _wait(lambda: agent.send("cu20State")["A"]["phase"] == "done" or None, "single worker done")
    state_a = agent.send("cu20State")["A"]
    temp_prefix = str(run_dir)

    prompts = _fake_cli_events(agent, "prompt", temp_prefix)
    hook_replies = _fake_cli_events(agent, "hook_reply", temp_prefix)
    driver_calls = _normalize_value(agent.driver_calls(), temp_prefix=temp_prefix)

    log_files = sorted((run_dir / "runs-A").glob("*.jsonl"))
    assert len(log_files) == 1, log_files
    raw_rows = [json.loads(line) for line in log_files[0].read_text(encoding="utf-8").splitlines()]
    log_events = _normalize_value(raw_rows, temp_prefix=temp_prefix)
    event_names = {row.get("event") for row in raw_rows}

    return {
        "uses_default_session": setup["A"]["uses_default_session"],
        "driver_session_id": setup["A"]["driver_session_id"],
        "phase": state_a["phase"],
        "message": state_a["message"],
        "driver_calls": driver_calls,
        "prompts": prompts,
        "hook_replies": hook_replies,
        "log_events": log_events,
        "forbidden_events_seen": sorted(
            name for name in FORBIDDEN_LOG_EVENTS if name in event_names
        ),
    }


def test_cu31_single_worker_baseline_file_is_valid_and_honest() -> None:
    # Linux-runnable contract check: baseline must never pretend to be captured when it is not.
    baseline = _load_baseline()
    assert baseline["schema_version"] == 2
    assert baseline["evidence"] == "simulation"
    assert isinstance(baseline["recorded"], bool)
    assert "CU31_UPDATE_BASELINE=1" in baseline["how_to_renew"]
    if baseline["recorded"]:
        expected = baseline["expected"]
        assert isinstance(expected, dict)
        for key in ("driver_calls", "prompts", "hook_replies", "log_events"):
            assert isinstance(expected.get(key), list)
    else:
        assert baseline["expected"] is None


@pytest.mark.macos
def test_cu31_disabled_path_matches_baseline_with_and_without_faults(
    harness_binary: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    # Breaks if single-worker mode alters driver calls, prompts, hook replies,
    # or log events when disabled multi-worker features receive fault inputs.
    baseline = _load_baseline()
    command_text = str(baseline["command_text"])

    clean_agent = Agent(harness_binary, tmp_path / "clean")
    try:
        clean = _capture_single_worker_run(
            clean_agent,
            tmp_path / "clean" / "state",
            command_text,
            inject_disabled_feature_faults=False,
        )
    finally:
        clean_agent.close()

    fault_agent = Agent(harness_binary, tmp_path / "fault")
    try:
        faulted = _capture_single_worker_run(
            fault_agent,
            tmp_path / "fault" / "state",
            command_text,
            inject_disabled_feature_faults=True,
        )
    finally:
        fault_agent.close()

    assert clean == faulted
    assert clean["forbidden_events_seen"] == []

    if os.environ.get("CU31_UPDATE_BASELINE") == "1":
        recorded_payload = {k: v for k, v in clean.items() if k != "forbidden_events_seen"}
        baseline["recorded"] = True
        baseline["how_made"] = (
            "Captured on macOS from tests/desktop/test_cu31_disabled_baseline.py "
            "with CU31_UPDATE_BASELINE=1."
        )
        baseline["expected"] = recorded_payload
        BASELINE_PATH.write_text(
            json.dumps(baseline, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return

    if not baseline["recorded"] or baseline["expected"] is None:
        pytest.skip(
            "baseline not yet recorded on macOS; run with CU31_UPDATE_BASELINE=1 "
            "to capture real normalized driver_calls, prompts, hook_replies, and log_events"
        )

    expected = baseline["expected"]
    for key in (
        "uses_default_session",
        "driver_session_id",
        "phase",
        "message",
        "driver_calls",
        "prompts",
        "hook_replies",
        "log_events",
    ):
        assert clean[key] == expected[key], f"baseline mismatch for {key}"
