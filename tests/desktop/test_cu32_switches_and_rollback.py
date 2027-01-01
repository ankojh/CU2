"""macOS harness tests for CU-32 switches, proof gating, and runtime rollback.

All tests are marked ``macos`` because they compile and drive the Swift
``prompt_agent_harness.swift`` binary. On Linux they are explicitly skipped.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.desktop.test_prompt_bar import (
    Agent,
    _cu23_write_cfg,
    _cu30_write_bg_cfg,
    _wait,
    harness_binary,  # noqa: F401
)


@pytest.fixture
def cu32_agent(harness_binary: Path, tmp_path: Path) -> Iterator[Agent]:  # noqa: F811
    instance = Agent(harness_binary, tmp_path / "agent")
    try:
        yield instance
    finally:
        instance.close()


@pytest.mark.macos
def test_cu32_all_16_switch_combinations_and_strict_bool(cu32_agent: Agent) -> None:
    # Breaks if any switch affects another, accepts non-bool values, or duplicates speech mode.
    res = cu32_agent.send("cu32SwitchMatrix")
    assert res["ok"] is True, res
    assert res["strict_failures"] == []
    assert res["combination_count"] == 16
    assert res["single_speech_key"] == "speechInputMode"

    # Verify SceneReader.identity batch on vs off returns identical result with old read order.
    batched = cu32_agent.send(
        "sceneIdentity",
        useBatch=True,
        fields=["AXButton", "AXCloseButton"],
        AXRole="AXButton",
        AXSubrole="AXCloseButton",
    )
    unbatched = cu32_agent.send(
        "sceneIdentity",
        useBatch=False,
        fields=["AXButton", "AXCloseButton"],
        AXRole="AXButton",
        AXSubrole="AXCloseButton",
    )
    assert batched["calls"] == ["batch"]
    assert unbatched["calls"] == ["AXRole", "AXSubrole"]
    assert (batched["role"], batched["subrole"]) == (unbatched["role"], unbatched["subrole"])

    secure_off = cu32_agent.send(
        "sceneIdentity",
        useBatch=False,
        fields=["AXSecureTextField", ""],
        AXRole="AXSecureTextField",
        AXSubrole="AXSecureTextField",
    )
    assert secure_off["calls"] == ["AXRole"]
    assert secure_off["role"] == ""


@pytest.mark.macos
def test_cu32_unproven_switches_stay_single_worker_and_log_reason(
    cu32_agent: Agent, tmp_path: Path
) -> None:
    # Breaks if requesting concurrency or background work bypasses driver proof.
    res = cu32_agent.send("cu32BlockedStatus", dir=str(tmp_path / "blocked_log"))
    assert res["ok"] is True
    assert res["max_workers"] == 1
    assert res["conc_requested"] is True
    assert res["conc_effective"] is False
    assert res["conc_reason"] == "driver_sessions_unproven"
    assert res["coord_conc_reason"] == "driver_sessions_unproven"
    assert res["bg_requested"] is True
    assert res["bg_effective"] is False
    assert res["bg_reason"] == "background_actions_unproven"
    assert res["coord_bg_reason"] == "background_actions_unproven"
    codes = {(e.get("code"), e.get("reason")) for e in res["task_control_events"]}
    assert ("concurrency_blocked", "driver_sessions_unproven") in codes
    assert ("background_blocked", "background_actions_unproven") in codes


ORIGIN = "http://127.0.0.1:41234"
SPLIT_REQUEST = f"Check {ORIGIN} for widget-pro and toggle Test switch in Fixture"
TARGETS = {
    ORIGIN: {"processKey": f"origin:{ORIGIN}", "isKnown": True, "writeKey": f"origin:{ORIGIN}"},
    "Fixture": {
        "processKey": "pid:100:start:1111",
        "isKnown": True,
        "writeKey": "pid:100:start:1111",
    },
}
PROVEN = [{"bundle_id": "local.deskagent.fixture", "role": "AXCheckBox", "action": "AXPress"}]
OFF = "Parallel off."


def _split_plan(native_request: str) -> dict[str, Any]:
    return {
        "version": 1,
        "goals": [
            {
                "id": "a",
                "request": "widget-pro",
                "effect": "read",
                "targets": [{"origin": ORIGIN}],
                "produces": [{"name": "total", "type": "short_text"}],
                "needs": [],
            },
            {
                "id": "b",
                "request": native_request,
                "effect": "draft",
                "targets": [{"app": "Fixture"}],
                "produces": [],
                "needs": [],
            },
        ],
    }


def _hold_press(agent: Agent, label: str) -> None:
    _cu30_write_bg_cfg(
        agent.home,
        label,
        {
            "pid": 100,
            "window_id": 101,
            "role": "AXCheckBox",
            "label": "Test switch",
            "actions": ["AXPress"],
            "hold": True,
        },
    )


def _release(agent: Agent, label: str) -> None:
    (agent.home / f"release_{label}").write_text("go", encoding="utf-8")


def _clicks(agent: Agent) -> int:
    """Presses that reached the outside world."""
    return len([e for e in agent.events("tool_run") if e.get("tool") == "click"])


def _phase(agent: Agent, key: str) -> str:
    return str(agent.send("cu20State")[key]["phase"])


def _two_foreground(agent: Agent, directory: Path) -> None:
    agent.send("cu20Setup", dir=str(directory), realGates=True)
    agent.send("cu21ConfigureWorld")
    agent.send("cu32InstallCursorRecorder")
    agent.send("cu20Prepare")
    _wait(lambda: len(agent.events("initialized")) >= 2 or None, "both initialized")


def _assert_other_gets_no_work(agent: Agent, clicks: int) -> None:
    """Nothing is replayed and B takes no new request, directly or by name."""
    agent.send("cu20Run", key="B", text="cu21 holdclick 200 201 again")
    routed = agent.send("cu32Route", text="task B: cu21 holdclick 200 201 named")
    assert "Task B is off" in routed["route_notice"]
    assert routed["B"]["phase"] != "running"
    assert agent.send("cu32Focus", key="B")["ok"] is False
    # A still works, and its run gives a replay the time to show up.
    _release(agent, "after")
    agent.send("cu20Run", key="A", text="cu21 holdclick 100 101 after")
    _wait(lambda: _clicks(agent) > clicks or None, "A acts again")
    _wait(lambda: _phase(agent, "A") == "done" or None, "A done again")
    assert _clicks(agent) == clicks + 1


@pytest.mark.macos
def test_cu32_rollback_both_idle_and_idempotent(cu32_agent: Agent, tmp_path: Path) -> None:
    # Breaks if rollback lets a second worker start work again or isn't idempotent.
    _two_foreground(cu32_agent, tmp_path / "rb_idle")
    res = cu32_agent.send("cu32DisableConcurrency", reason=OFF)
    assert res["changed"] is True
    assert res["worker_limit"] == 1
    assert (res["status_effective"], res["status_reason"]) == (False, "concurrency_disabled")
    assert res["second_create_rejected"] is True
    assert res["active_leases"] == 0
    assert res["panel_reservations"] == 0
    assert res["workers"]["B"]["worker_id"] in res["released_cursors"]
    assert res["route_notice"] is None
    assert [r["slot"] for r in res["rows"]] == ["A"]

    assert cu32_agent.send("cu32DisableConcurrency", reason="Second call.")["changed"] is False
    _assert_other_gets_no_work(cu32_agent, 0)


@pytest.mark.macos
def test_cu32_rollback_other_acting_finishes_once_and_focused_goes_on(
    cu32_agent: Agent, tmp_path: Path
) -> None:
    # Breaks if rollback kills B's sent action, drops its window protection early,
    # resets the shared driver, or stops A.
    agent = cu32_agent
    _two_foreground(agent, tmp_path / "rb_acting")
    agent.send("cu20Run", key="B", text="cu21 holdclick 200 201 rbB")
    _wait(lambda: agent.send("cu21State")["active_count"] == 1 or None, "B acting")
    agent.send("cu20Run", key="A", text="cu21 holdclick 200 201 rbA")
    _wait(lambda: agent.send("cu21State")["waiter_count"] == 1 or None, "A waits for B's window")
    stops_before = agent.driver_calls().count(["stop"])

    rb = agent.send("cu32DisableConcurrency", reason=OFF)
    assert rb["workers"]["B"]["draining"] is True
    assert rb["workers"]["A"]["phase"] == "running"
    assert rb["route_notice"] == f"Task B was stopped. {OFF}"
    assert {r["slot"]: r["stop"] for r in rb["rows"]} == {"A": True, "B": True}
    # B still holds its window: A may not act on it before B's action ended.
    assert rb["active_leases"] == 1
    assert _clicks(agent) == 1

    _release(agent, "rbB")
    _wait(lambda: _phase(agent, "B") == "stopped" or None, "B finished its action and stopped")
    assert agent.send("cu20State")["B"]["message"] == OFF
    _release(agent, "rbA")
    _wait(lambda: _phase(agent, "A") in ("done", "failed") or None, "A ended")
    assert _phase(agent, "A") == "done"
    assert agent.driver_calls().count(["stop"]) == stops_before
    assert agent.send("cu21State")["active_count"] == 0
    _assert_other_gets_no_work(agent, _clicks(agent))


@pytest.mark.macos
@pytest.mark.parametrize("how", ["timeout", "stop", "stop_all", "engine_loss"])
def test_cu32_rollback_hung_action_ends_and_is_not_repeated(
    cu32_agent: Agent, tmp_path: Path, how: str
) -> None:
    # Breaks if an action that never answers keeps B running for ever, or is sent again.
    agent = cu32_agent
    _two_foreground(agent, tmp_path / "rb_hung")
    agent.send("cu20Run", key="B", text="cu21 holdclick 200 201 never")
    _wait(lambda: _clicks(agent) == 1 or None, "B acting")
    rb = agent.send(
        "cu32DisableConcurrency", reason=OFF, drainTimeout=0.3 if how == "timeout" else 60
    )
    assert rb["workers"]["B"]["draining"] is True
    if how == "stop":
        agent.send("cu20Stop", key="B")
    elif how == "stop_all":
        agent.send("cu20StopAll")
    elif how == "engine_loss":
        (agent.home / "die_never").write_text("go", encoding="utf-8")
    ended = "failed" if how == "engine_loss" else "stopped"
    _wait(lambda: _phase(agent, "B") == ended or None, "B ended")
    after = agent.send("cu32DisableConcurrency")
    assert after["workers"]["B"]["draining"] is False
    assert after["active_leases"] == 0
    assert _clicks(agent) == 1
    # A goes on. What B's action did is unknown, so A has to look first.
    _wait(
        lambda: agent.send("cu20State")["A"]["driver_reset_active"] is False or None, "driver back"
    )
    agent.send("cu20Run", key="A", text="cu21 lookclick 100 101 next")
    _wait(lambda: _phase(agent, "A") == "done" or None, "A done")
    assert agent.send("cu20State")["A"]["message"].startswith("cu21 lookclick ok")
    assert _clicks(agent) == 1


@pytest.mark.macos
def test_cu32_rollback_while_other_waits_for_grant(cu32_agent: Agent, tmp_path: Path) -> None:
    # Breaks if a queued lease waiter stays held or runs after rollback.
    agent = cu32_agent
    _two_foreground(agent, tmp_path / "rb_grant")
    agent.send("cu21SetGateLimit", limit=5.0)
    agent.send("cu20Run", key="A", text="cu21 holdclick 100 101 holdA")
    _wait(lambda: agent.send("cu21State")["active_count"] == 1 or None, "A holds lease")
    agent.send("cu20Run", key="B", text="cu21 holdclick 100 101 waitB")
    _wait(lambda: agent.send("cu21State")["waiter_count"] == 1 or None, "B waits for grant")

    rb = agent.send("cu32DisableConcurrency", reason=OFF)
    assert rb["changed"] is True
    assert rb["workers"]["B"]["phase"] == "stopped"
    row = next(r for r in rb["rows"] if r["slot"] == "B")
    assert (row["state"], row["activity"]) == ("stopped", OFF)
    assert agent.send("cu21State")["waiter_count"] == 0

    _release(agent, "waitB")
    _release(agent, "holdA")
    _wait(lambda: _phase(agent, "A") == "done" or None, "A finishes")
    assert _clicks(agent) == 1
    _assert_other_gets_no_work(agent, 1)


@pytest.mark.macos
def test_cu32_rollback_while_other_waits_for_approval(cu32_agent: Agent, tmp_path: Path) -> None:
    # Breaks if rollback leaves an approval card queued or open for the non-focused worker.
    cu32_agent.send(
        "cu23Setup", dir=str(tmp_path / "rb_approval"), single=False, withForegroundB=True
    )
    cu32_agent.send("cu23SetWorld", modals={"100": True})
    _cu23_write_cfg(
        cu32_agent,
        "cu32_a",
        {"pid": 100, "window_id": 101, "snapshot_id": "s00003201"},
    )
    cu32_agent.send("cu20Run", key="A", text="cu23 read_click cu32_a")
    _wait(
        lambda: (
            (
                cu32_agent.send("cu28State")["active_card_slot"] == "A"
                and cu32_agent.send("cu28State")["A"]["paused"] is True
            )
            or None
        ),
        "A approval card open",
    )
    assert cu32_agent.send("cu32Focus", key="B")["ok"] is True
    rb = cu32_agent.send("cu32DisableConcurrency", reason=OFF)
    assert rb["changed"] is True
    assert rb["approval_active"] is False
    assert rb["approval_queued"] == 0
    assert rb["workers"]["A"]["has_foreground_prompt"] is False
    assert rb["workers"]["A"]["has_bg_pending"] is False
    assert rb["workers"]["A"]["phase"] == "stopped"
    assert _clicks(cu32_agent) == 0


@pytest.mark.macos
def test_cu32_rollback_split_before_plan(cu32_agent: Agent, tmp_path: Path) -> None:
    # Before its plan the request goes on as one ordinary task; the late plan is ignored.
    agent = cu32_agent
    agent.send("cu30Setup", dir=str(tmp_path / "pre"), withSupport=False, withBgWorker=False)
    agent.send("cu32InstallCursorRecorder")
    agent.send(
        "cu30Configure",
        hold=True,
        withBrowserFactory=True,
        targets=TARGETS,
        plan=_split_plan("cu23 plan s1"),
    )
    agent.send("cu20Run", key="A", text=SPLIT_REQUEST)
    st = agent.send("cu30State")
    assert (st["runner_active"], st["plan_calls"]) == (True, 1)
    rb = agent.send("cu32DisableConcurrency", reason=OFF)
    assert rb["changed"] is True
    assert rb["runner_active"] is False
    assert rb["workers"]["A"]["phase"] == "running"
    agent.send("cu27DeliverPlan", plan=_split_plan("cu23 plan s1"))
    _wait(lambda: _phase(agent, "A") != "running" or None, "A ran the request itself")
    st = agent.send("cu30State")
    assert st["browser_start_count"] == 0
    assert st["plan_calls"] == 1


@pytest.mark.macos
def test_cu32_rollback_split_after_plan_and_browser_part(cu32_agent: Agent, tmp_path: Path) -> None:
    # Both parts run: the browser part stops, a sent press ends once, the result is joined.
    agent = cu32_agent
    agent.send(
        "cu30Setup",
        dir=str(tmp_path / "post"),
        withSupport=True,
        withBgWorker=True,
        proven=PROVEN,
    )
    _hold_press(agent, "sw_rb")
    agent.send("cu32InstallCursorRecorder")
    agent.send(
        "cu30Configure",
        withBrowserFactory=True,
        targets=TARGETS,
        plan=_split_plan("cu23 read_click sw_rb"),
    )
    agent.send("cu20Run", key="A", text=SPLIT_REQUEST)
    _wait(lambda: _clicks(agent) == 1 or None, "both parts under way")
    rb = agent.send("cu32DisableConcurrency", reason=OFF)
    assert rb["changed"] is True
    assert rb["browser_stopped"] is True
    assert "a" in rb["released_cursors"]
    _release(agent, "sw_rb")
    _wait(lambda: agent.send("cu30State")["join_outcome"] or None, "parts joined")
    st = agent.send("cu30State")
    assert st["runner_active"] is False
    assert st["join_all_verified"] is False
    assert st["browser_start_count"] == 1
    assert _clicks(agent) == 1


@pytest.mark.macos
def test_cu32_rollback_split_queued_part_never_starts(cu32_agent: Agent, tmp_path: Path) -> None:
    # The part that waits for its turn never starts, even when the first part ends well.
    agent = cu32_agent
    agent.send("cu30Setup", dir=str(tmp_path / "queued"), withSupport=False, withBgWorker=False)
    _hold_press(agent, "sw_q")
    agent.send("cu32InstallCursorRecorder")
    agent.send(
        "cu30Configure",
        withBrowserFactory=True,
        targets=TARGETS,
        plan=_split_plan("cu23 read_click sw_q"),
    )
    agent.send("cu20Run", key="A", text=SPLIT_REQUEST)
    _wait(lambda: agent.send("cu30State")["browser_started"] or None, "browser part runs")
    assert agent.send("cu32DisableConcurrency", reason=OFF)["changed"] is True
    _wait(lambda: agent.send("cu30State")["join_outcome"] or None, "joined")
    st = agent.send("cu30State")
    assert st["runner_active"] is False
    assert _phase(agent, "A") in ("stopped", "failed", "done")
    assert _clicks(agent) == 0
