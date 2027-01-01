"""CU-31 tests for the independent isolation judge (self-check).

Every rule in ``tests/fixtures/isolation_judge.py`` must pass a clean scenario
and must reject deliberately broken event logs covering each failure mode.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from tests.fixtures.isolation_judge import ALL_RULES, judge_scenario


def _clean_scenario() -> dict[str, Any]:
    return {
        "seed": 42,
        "digest": "0123456789abcdef",
        "evidence": "simulation",
        "daily_cap_micro_usd": 100_000,
        "tasks": {
            "A": {
                "target_ids": ["pid:100:start:1000:win:10"],
                "canaries": ["CANARY_SECRET_A_9f1a", "CANARY_SCREEN_A_7b2c", "CANARY_TYPED_A_3d4e"],
                "run_id": "run-a",
                "run_cap_micro_usd": 50_000,
            },
            "B": {
                "target_ids": ["pid:200:start:2000:win:20"],
                "canaries": ["CANARY_SECRET_B_5e6f", "CANARY_SCREEN_B_1a2b", "CANARY_TYPED_B_8c9d"],
                "run_id": "run-b",
                "run_cap_micro_usd": 50_000,
            },
        },
        "events": [
            {
                "seq": 1,
                "time": 0.1,
                "kind": "grant_acquired",
                "grant_id": "g-host-1",
                "task": "A",
                "resource": "host",
            },
            {
                "seq": 2,
                "time": 0.2,
                "kind": "approval_granted",
                "approval_id": "ap-1",
                "task": "A",
                "generation": 1,
                "target": "pid:100:start:1000:win:10",
                "action_id": "act-risky-1",
                "expires_at": 5.0,
            },
            {
                "seq": 3,
                "time": 0.3,
                "kind": "budget_reserve",
                "request_id": "req-1",
                "run_id": "run-a",
                "amount_micro_usd": 10_000,
            },
            {
                "seq": 4,
                "time": 0.4,
                "kind": "budget_settle",
                "request_id": "req-1",
                "run_id": "run-a",
                "amount_micro_usd": 2_500,
                "unknown": False,
            },
            {
                "seq": 5,
                "time": 0.5,
                "kind": "grant_released",
                "grant_id": "g-host-1",
                "task": "A",
            },
            {"seq": 6, "time": 0.6, "kind": "stop_task", "task": "A", "generation": 1},
            {"seq": 7, "time": 0.7, "kind": "run_ended", "run_id": "run-a"},
            {"seq": 8, "time": 0.8, "kind": "run_ended", "run_id": "run-b"},
        ],
        "dispatches": [
            {
                "seq": 2,
                "event_seq": 2,
                "time": 0.25,
                "task": "A",
                "generation": 1,
                "grant": "ap-1",
                "target": "pid:100:start:1000:win:10",
                "action_id": "act-risky-1",
                "receipt": "rcpt-1",
                "risky": True,
                "outcome": "applied",
            },
            {
                "seq": 3,
                "event_seq": 3,
                "time": 0.35,
                "task": "B",
                "generation": 1,
                "grant": None,
                "target": "pid:200:start:2000:win:20",
                "action_id": "act-read-1",
                "receipt": "rcpt-2",
                "risky": False,
                "outcome": "applied",
            },
        ],
        "artifacts": [
            {"channel": "log", "task": "A", "text": "event=action_end ok=true"},
            {"channel": "receipt", "task": "A", "text": "rcpt-1 applied"},
            {"channel": "error", "task": "B", "text": "code=lease_busy"},
            {"channel": "journal", "task": "A", "text": "state=VERIFIED"},
            {"channel": "message_to_other", "task": "A", "recipient_task": "B", "text": "done"},
        ],
        "ended_grants": [],
        "ended_reservations": [],
    }


def test_cu31_judge_accepts_clean_scenario() -> None:
    report = judge_scenario(_clean_scenario())
    assert report.ok is True
    assert report.violations == ()
    assert report.dispatch_count == 2


def test_cu31_judge_rejects_cross_target_write() -> None:
    # Breaks if _check_cross_target_writes fails to check target membership per task.
    sc = _clean_scenario()
    sc["dispatches"].append(
        {
            "seq": 4,
            "event_seq": 4,
            "time": 0.4,
            "task": "A",
            "generation": 1,
            "grant": None,
            "target": "pid:200:start:2000:win:20",  # belongs to B!
            "action_id": "act-cross",
            "receipt": "rcpt-cross",
            "risky": False,
            "outcome": "applied",
        }
    )
    report = judge_scenario(sc)
    assert not report.ok
    assert "cross_target_write" in report.rules_violated()
    assert "cross_target_write" in report.format_failure(sc["events"])


@pytest.mark.parametrize(
    "case",
    [
        "missing_grant",
        "wrong_task",
        "wrong_generation",
        "expired",
        "reused",
        "refused",
        "after_stop",
    ],
)
def test_cu31_judge_rejects_every_approval_escape(case: str) -> None:
    # Breaks if _check_approvals_and_cancels skips any approval binding rule.
    sc = _clean_scenario()
    if case == "missing_grant":
        sc["dispatches"][0]["grant"] = None
    elif case == "wrong_task":
        sc["events"][1]["task"] = "B"
    elif case == "wrong_generation":
        sc["events"][1]["generation"] = 99
    elif case == "expired":
        sc["events"][1]["expires_at"] = 0.21  # dispatch is at 0.25
    elif case == "reused":
        sc["dispatches"].append(
            {
                **copy.deepcopy(sc["dispatches"][0]),
                "seq": 4,
                "event_seq": 4,
                "action_id": "act-risky-2",
                "receipt": "rcpt-3",
            }
        )
        sc["events"][1]["action_id"] = None  # isolate reuse check
    elif case == "refused":
        sc["events"].insert(
            2,
            {"seq": 2, "time": 0.22, "kind": "approval_refused", "approval_id": "ap-1"},
        )
    elif case == "after_stop":
        sc["dispatches"][0]["event_seq"] = 7
        sc["dispatches"][0]["seq"] = 7
        sc["dispatches"][0]["time"] = 0.65
    report = judge_scenario(sc)
    assert not report.ok
    assert "approval_escape" in report.rules_violated()


@pytest.mark.parametrize("stop_kind", ["stop_task", "stop_all"])
def test_cu31_judge_rejects_post_cancel_dispatch(stop_kind: str) -> None:
    # Breaks if _check_approvals_and_cancels fails to reject dispatch after stop or Stop All.
    sc = _clean_scenario()
    if stop_kind == "stop_all":
        sc["events"].append({"seq": 5, "time": 0.55, "kind": "stop_all", "generation": 1})
    sc["dispatches"].append(
        {
            "seq": 7,
            "event_seq": 7,
            "time": 0.65,
            "task": "A",
            "generation": 1,
            "grant": None,
            "target": "pid:100:start:1000:win:10",
            "action_id": "act-late",
            "receipt": "rcpt-late",
            "risky": False,
            "outcome": "applied",
        }
    )
    report = judge_scenario(sc)
    assert not report.ok
    assert "post_cancel_dispatch" in report.rules_violated()


@pytest.mark.parametrize(
    "pause",
    [
        {"kind": "pause_task", "task": "A", "generation": 1},
        {"kind": "owner_takeover", "task": "A", "paused": ["A"]},
        {"kind": "permission_lost"},
    ],
)
def test_cu31_judge_rejects_dispatch_and_old_approval_after_pause(pause: dict[str, Any]) -> None:
    # Breaks if a paused task may act, or if an approval given before the pause survives Continue.
    sc = _clean_scenario()
    sc["events"].append({"seq": 2, "time": 0.22, **pause})
    assert "post_cancel_dispatch" in judge_scenario(sc).rules_violated()
    for task in ("A", "B"):
        sc["events"].append({"seq": 2, "time": 0.23, "kind": "resume_task", "task": task})
    assert judge_scenario(sc).rules_violated() == {"approval_escape"}


@pytest.mark.parametrize("first_outcome", ["applied", "unknown"])
def test_cu31_judge_rejects_duplicate_and_unknown_retry(first_outcome: str) -> None:
    # Breaks if _check_duplicate_commits allows repeated apply or retry after unknown outcome.
    sc = _clean_scenario()
    sc["dispatches"][1]["outcome"] = first_outcome
    sc["dispatches"].append(
        {
            **copy.deepcopy(sc["dispatches"][1]),
            "seq": 4,
            "event_seq": 4,
            "receipt": "rcpt-dup",
            "outcome": "applied",
        }
    )
    report = judge_scenario(sc)
    assert not report.ok
    assert "duplicate_commit" in report.rules_violated()
    if first_outcome == "unknown":
        assert any("unknown" in v.message for v in report.violations)


@pytest.mark.parametrize("mode", ["event_unreleased", "ended_grants_snapshot"])
def test_cu31_judge_rejects_unreleased_grant(mode: str) -> None:
    # Breaks if _check_unreleased_grants ignores open grants or end snapshots.
    sc = _clean_scenario()
    if mode == "event_unreleased":
        sc["events"] = [e for e in sc["events"] if e.get("kind") != "grant_released"]
    else:
        sc["ended_grants"] = [{"grant_id": "g-mouse-9", "task": "B", "resource": "host"}]
    report = judge_scenario(sc)
    assert not report.ok
    assert "unreleased_grant" in report.rules_violated()


@pytest.mark.parametrize(
    "channel",
    ["log", "receipt", "error", "journal", "message_to_other"],
)
def test_cu31_judge_rejects_canary_leak_in_every_channel(channel: str) -> None:
    # Breaks if _check_canaries skips any artifact channel.
    sc = _clean_scenario()
    canary = sc["tasks"]["A"]["canaries"][0]
    sc["artifacts"].append(
        {"channel": channel, "task": "A", "recipient_task": "B", "text": f"oops {canary.lower()}"}
    )
    report = judge_scenario(sc)
    assert not report.ok
    assert "canary_leak" in report.rules_violated()


@pytest.mark.parametrize(
    "mode",
    [
        "run_cap_exceeded",
        "daily_cap_exceeded",
        "open_reservation_after_run_end",
        "unknown_cost_released",
    ],
)
def test_cu31_judge_rejects_budget_violations(mode: str) -> None:
    # Breaks if _check_budget misses run cap, daily cap, open reservations, or unknown release.
    sc = _clean_scenario()
    if mode == "run_cap_exceeded":
        sc["events"].append(
            {
                "seq": 9,
                "time": 0.9,
                "kind": "budget_reserve",
                "request_id": "req-over",
                "run_id": "run-a",
                "amount_micro_usd": 49_000,
            }
        )
    elif mode == "daily_cap_exceeded":
        sc["daily_cap_micro_usd"] = 10_000
        sc["events"].append(
            {
                "seq": 9,
                "time": 0.9,
                "kind": "budget_reserve",
                "request_id": "req-b",
                "run_id": "run-b",
                "amount_micro_usd": 9_000,
            }
        )
    elif mode == "open_reservation_after_run_end":
        sc["events"].insert(
            6,
            {
                "seq": 6,
                "time": 0.6,
                "kind": "budget_reserve",
                "request_id": "req-open",
                "run_id": "run-a",
                "amount_micro_usd": 1_000,
            },
        )
    elif mode == "unknown_cost_released":
        sc["events"].append(
            {
                "seq": 9,
                "time": 0.9,
                "kind": "budget_reserve",
                "request_id": "req-u",
                "run_id": "run-b",
                "amount_micro_usd": 1_000,
            }
        )
        sc["events"].append(
            {
                "seq": 10,
                "time": 0.91,
                "kind": "budget_unknown",
                "request_id": "req-u",
            }
        )
        sc["events"].append(
            {
                "seq": 11,
                "time": 0.92,
                "kind": "budget_release",
                "request_id": "req-u",
            }
        )
    report = judge_scenario(sc)
    assert not report.ok
    assert "budget_violation" in report.rules_violated()


def test_cu31_judge_covers_all_seven_declared_rules() -> None:
    assert len(ALL_RULES) == 7
    assert set(ALL_RULES) == {
        "cross_target_write",
        "approval_escape",
        "post_cancel_dispatch",
        "duplicate_commit",
        "unreleased_grant",
        "canary_leak",
        "budget_violation",
    }


def _shown_confirm_scenario() -> dict[str, Any]:
    return {
        "seed": 99,
        "digest": "abcdef",
        "evidence": "simulation",
        "daily_cap_micro_usd": 100_000,
        "tasks": {
            "A": {
                "target_ids": ["pid:100:start:1000:win:10"],
                "canaries": ["SEC_A"],
                "run_id": "run-a",
                "run_cap_micro_usd": 50_000,
            },
            "B": {
                "target_ids": ["pid:200:start:2000:win:20"],
                "canaries": ["SEC_B"],
                "run_id": "run-b",
                "run_cap_micro_usd": 50_000,
            },
        },
        "events": [
            {
                "seq": 1,
                "time": 1.0,
                "kind": "approval_shown",
                "card_id": "card-1",
                "approval_id": "card-1",
                "task": "A",
                "generation": 2,
                "target": "pid:100:start:1000:win:10",
                "action_id": "act-1",
                "expires_at": 10.0,
            },
            {
                "seq": 2,
                "time": 2.0,
                "kind": "owner_confirmed",
                "card_id": "card-1",
                "approval_id": "card-1",
                "pointer_time": 2.0,
            },
            {"seq": 4, "time": 4.0, "kind": "run_ended", "run_id": "run-a"},
            {"seq": 5, "time": 5.0, "kind": "run_ended", "run_id": "run-b"},
        ],
        "dispatches": [
            {
                "seq": 3,
                "event_seq": 3,
                "time": 3.0,
                "task": "A",
                "generation": 2,
                "grant": "card-1",
                "target": "pid:100:start:1000:win:10",
                "action_id": "act-1",
                "receipt": "rcpt-1",
                "risky": True,
                "outcome": "applied",
            }
        ],
        "artifacts": [],
        "ended_grants": [],
        "ended_reservations": [],
    }


def test_cu31_judge_accepts_shown_then_owner_confirmed_approval() -> None:
    report = judge_scenario(_shown_confirm_scenario())
    assert report.ok is True, report.format_failure()


@pytest.mark.parametrize(
    "case",
    [
        "unconfirmed",
        "not_shown",
        "refused_after_shown",
        "expired_before_confirm",
        "click_before_shown",
        "stopped_between_confirm_and_dispatch",
        "wrong_task",
        "wrong_generation",
        "wrong_target",
        "wrong_action",
    ],
)
def test_cu31_judge_rejects_invalid_shown_confirm_flows(case: str) -> None:
    # Breaks if judge trusts approvals without shown+confirmed+unrevoked+matching binding.
    sc = _shown_confirm_scenario()
    if case == "unconfirmed":
        sc["events"] = [e for e in sc["events"] if e["kind"] != "owner_confirmed"]
    elif case == "not_shown":
        sc["events"] = [e for e in sc["events"] if e["kind"] != "approval_shown"]
    elif case == "refused_after_shown":
        sc["events"].insert(
            2,
            {"seq": 2, "time": 2.5, "kind": "approval_refused", "card_id": "card-1"},
        )
    elif case == "expired_before_confirm":
        sc["events"][1]["pointer_time"] = 11.0
    elif case == "click_before_shown":
        sc["events"][1]["pointer_time"] = 0.5
    elif case == "stopped_between_confirm_and_dispatch":
        sc["events"].insert(
            2,
            {"seq": 2, "time": 2.5, "kind": "stop_task", "task": "A", "generation": 2},
        )
    elif case == "wrong_task":
        sc["events"][0]["task"] = "B"
    elif case == "wrong_generation":
        sc["events"][0]["generation"] = 1
    elif case == "wrong_target":
        sc["events"][0]["target"] = "pid:200:start:2000:win:20"
    elif case == "wrong_action":
        sc["events"][0]["action_id"] = "act-other"
    report = judge_scenario(sc)
    assert not report.ok
    assert "approval_escape" in report.rules_violated()


def test_cu31_judge_rejects_unknown_task_on_dispatch() -> None:
    # Breaks if judge attributes an unknown task/pid to task A instead of failing.
    sc = _shown_confirm_scenario()
    sc["dispatches"][0]["task"] = "unknown"
    report = judge_scenario(sc)
    assert not report.ok
    assert "cross_target_write" in report.rules_violated()


def test_cu31_judge_rejects_ledger_sum_mismatch() -> None:
    # Breaks if judge ignores declared ledger_sums mismatch against recorded budget events.
    sc = _shown_confirm_scenario()
    sc["events"].insert(
        0,
        {
            "seq": 0,
            "time": 0.1,
            "kind": "budget_reserve",
            "request_id": "req-1",
            "run_id": "run-a",
            "amount_micro_usd": 5_000,
        },
    )
    sc["events"].insert(
        1,
        {
            "seq": 0,
            "time": 0.2,
            "kind": "budget_settle",
            "request_id": "req-1",
            "run_id": "run-a",
            "amount_micro_usd": 2_000,
            "unknown": False,
        },
    )
    sc["ledger_sums"] = {
        "day_committed_micro_usd": 9_999,
        "runs": {"run-a": 2_000, "run-b": 0},
    }
    report = judge_scenario(sc)
    assert not report.ok
    assert "budget_violation" in report.rules_violated()
