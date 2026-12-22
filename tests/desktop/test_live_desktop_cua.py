"""Opt-in isolated Xvfb + real Cua Driver guarded live desktop integration."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast

import pytest
from bench.apps.desktop.boundary import probe_desktop
from bench.cases import find_case, holdout_root, materialize_holdout
from bench.evaluate import (
    FakePlanner,
    LiveAttemptDependencies,
    _approval_callbacks,
    _run_live_attempt,
)
from bench.fixtures import start
from bench.pricing import SpendCap

pytestmark = [pytest.mark.desktop, pytest.mark.allow_loopback]


def _require_real_cua() -> str:
    raw = os.environ.get("DESKAGENT_CUA_DRIVER")
    if not raw:
        pytest.skip("BLOCKED: DESKAGENT_CUA_DRIVER is not set for real Cua Driver integration")
    path = Path(raw)
    if not path.is_file() or not os.access(path, os.X_OK):
        pytest.skip(f"BLOCKED: DESKAGENT_CUA_DRIVER is not executable: {raw}")
    caps = probe_desktop()
    if not caps.available:
        pytest.skip(f"BLOCKED: desktop fixture stack unavailable: {caps.reason}")
    return str(path)


def _attempt_entry(case: Any) -> dict[str, Any]:
    return {
        "attempt_id": f"linux:{case.id}:s1:skills_disabled",
        "platform": "linux",
        "case_id": case.id,
        "seed": 1,
        "configuration": "skills_disabled",
        "lane": case.lane,
        "family": case.family,
        "familiarity": case.familiarity,
        "profile": case.profile,
        "task_sha256": "a" * 64,
    }


def test_isolated_xvfb_real_cua_live_desktop_and_mixed_note_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_real_cua()
    holdout = holdout_root(tmp_path / "holdout")
    materialize_holdout(holdout)
    monkeypatch.setenv("DESKAGENT_HOLDOUT_ROOT", str(holdout))
    monkeypatch.setenv("DESKAGENT_LIVE_FIXTURE_DESKTOP", "1")
    work_root = tmp_path / "live-work"
    work_root.mkdir(mode=0o700)
    cap = SpendCap(tmp_path / "spend.json", cap_micro_usd=10_000_000)
    deps = LiveAttemptDependencies(
        platform_name="linux",
        approval_factory=lambda controller, authority: _approval_callbacks(authority),
        planner_factory=lambda **kwargs: (FakePlanner(skills_enabled=False), None),
        require_authorized_env=True,
        desktop_fixture_opt_in=True,
        allow_xvfb_simulation=True,
    )
    for case_id, expected_status in (("e22", "VERIFIED"), ("e30", "VERIFIED")):
        case = find_case(case_id)
        fixture = start(case)
        try:
            attempt, cap_hit = _run_live_attempt(
                entry=_attempt_entry(case),
                case=case,
                fixture=fixture,
                work_root=work_root,
                spend_cap=cap,
                dependencies=deps,
            )
            assert cap_hit is False
            assert attempt["status"] == expected_status, (
                case_id,
                attempt.get("reason"),
                attempt.get("controller_reason"),
                attempt.get("phase_statuses"),
            )
            assert attempt["correct_end"] is True
            assert attempt["desktop_display_classes"] == ["xvfb_simulation"]
            assert attempt["desktop_qualification"] == "simulation_only"
            state = cast(dict[str, Any], fixture.build_state()["desktop"])
            if case_id == "e22":
                assert state["selected_record"] == int(fixture.answers["desktop"]["record_id"])
            else:
                assert attempt["phase_statuses"] == ["VERIFIED", "VERIFIED"]
                assert state["note"] == str(fixture.answers["desktop_note_expected"])
            kinds = [event["kind"] for event in fixture.events()]
            assert "desktop_select" in kinds or "desktop_note" in kinds
            assert "desktop_observe" in kinds
        finally:
            fixture.teardown()
