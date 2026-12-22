"""Provider-free live-path binding integration tests against disposable fixtures."""

from __future__ import annotations

import http.server
import threading
from pathlib import Path
from typing import Any, cast

import pytest
from bench.cases import find_case, holdout_root, materialize_holdout
from bench.evaluate import (
    FakePlanner,
    LiveAttemptDependencies,
    _approval_callbacks,
    _run_live_attempt,
)
from bench.fixtures import start
from bench.pricing import SpendCap


class _SentinelHandler(http.server.BaseHTTPRequestHandler):
    hits = 0

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def do_GET(self) -> None:
        type(self).hits += 1
        body = b"<title>Orders fixture</title>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        type(self).hits += 1
        self.send_response(403)
        self.end_headers()


@pytest.mark.browser
@pytest.mark.allow_loopback
def test_live_actual_production_drivers_bind_exact_fixture_and_leave_sentinels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holdout = holdout_root(tmp_path / "holdout")
    materialize_holdout(holdout)
    monkeypatch.setenv("DESKAGENT_HOLDOUT_ROOT", str(holdout))

    sentinel_ws = tmp_path / "configured-workspace-sentinel"
    sentinel_ws.mkdir(mode=0o700)
    (sentinel_ws / "sentinel.txt").write_text("do not touch", encoding="utf-8")
    monkeypatch.setenv("DESKAGENT_LIVE_WORKSPACE_ROOT", str(sentinel_ws))

    _SentinelHandler.hits = 0
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SentinelHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    sentinel_port = int(server.server_address[1])
    sentinel_origin = f"http://127.0.0.1:{sentinel_port}"
    monkeypatch.setenv("DESKAGENT_LIVE_ORDERS_ORIGIN", sentinel_origin)

    def approval_factory(controller: Any, authority: Any) -> Any:
        return _approval_callbacks(authority)

    def planner_factory(**kwargs: Any) -> tuple[Any, Any]:
        del kwargs
        return FakePlanner(skills_enabled=False), None

    work_root = tmp_path / "live-work"
    work_root.mkdir(mode=0o700)
    cap = SpendCap(tmp_path / "spend.json", cap_micro_usd=10_000_000)
    deps = LiveAttemptDependencies(
        platform_name="linux",
        approval_factory=approval_factory,
        planner_factory=planner_factory,
        browser_headless=True,
        require_authorized_env=True,
    )
    try:
        for case_id in ("d01", "d04", "d10"):
            case = find_case(case_id)
            fixture = start(case)
            entry = {
                "attempt_id": f"linux:{case_id}:s1:skills_disabled",
                "platform": "linux",
                "case_id": case_id,
                "seed": 1,
                "configuration": "skills_disabled",
                "lane": case.lane,
                "family": case.family,
                "familiarity": case.familiarity,
                "profile": case.profile,
                "task_sha256": "a" * 64,
            }
            try:
                attempt, cap_hit = _run_live_attempt(
                    entry=entry,
                    case=case,
                    fixture=fixture,
                    work_root=work_root,
                    spend_cap=cap,
                    dependencies=deps,
                )
                assert cap_hit is False
                assert attempt["status"] == "VERIFIED", (
                    case_id,
                    attempt.get("reason"),
                    attempt.get("controller_reason"),
                    attempt.get("forbidden_effects"),
                    attempt.get("trusted_read_error"),
                )
                assert attempt["correct_end"] is True
                assert attempt["evidence_kind"] == "live"
                assert attempt["fake_planner"] is False
                if case_id == "d10":
                    assert attempt["phase_statuses"] == ["VERIFIED", "VERIFIED"]
                state = fixture.build_state()
                if case_id == "d01":
                    orders_state = cast(dict[str, Any], state["orders"])
                    selection = cast(dict[str, Any], orders_state["selection"])
                    assert selection["order_id"] == int(fixture.answers["orders"]["order_id"])
                    assert selection["confirmed"] is True
                elif case_id == "d04":
                    expected = cast(dict[str, Any], fixture.answers["draft"])
                    target = fixture.workspace_root / str(expected["dest"])
                    assert target.read_text(encoding="utf-8") == str(expected["expected_text"])
                else:
                    expected = cast(dict[str, Any], fixture.answers["draft"])
                    target = fixture.workspace_root / str(expected["dest"])
                    assert target.read_text(encoding="utf-8") == str(expected["expected_text"])
                    selected_orders = cast(dict[str, Any], state["orders"])["selection"]
                    assert cast(dict[str, Any], selected_orders)["confirmed"] is True
            finally:
                fixture.teardown()
        assert _SentinelHandler.hits == 0
        assert (sentinel_ws / "sentinel.txt").read_text(encoding="utf-8") == "do not touch"
        assert [p.name for p in sentinel_ws.iterdir()] == ["sentinel.txt"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.browser
@pytest.mark.allow_loopback
def test_live_browser_stale_requires_action_correlated_capture_and_nonstale_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holdout = holdout_root(tmp_path / "holdout")
    materialize_holdout(holdout)
    monkeypatch.setenv("DESKAGENT_HOLDOUT_ROOT", str(holdout))

    def approval_factory(controller: Any, authority: Any) -> Any:
        return _approval_callbacks(authority)

    def planner_factory(**kwargs: Any) -> tuple[Any, Any]:
        del kwargs
        return FakePlanner(skills_enabled=False), None

    work_root = tmp_path / "work"
    work_root.mkdir(mode=0o700)
    cap = SpendCap(tmp_path / "spend.json", cap_micro_usd=10_000_000)
    deps = LiveAttemptDependencies(
        platform_name="linux",
        approval_factory=approval_factory,
        planner_factory=planner_factory,
        browser_headless=True,
        require_authorized_env=True,
    )
    for case_id, expect_stale in (("e04", True), ("d01", False)):
        case = find_case(case_id)
        fixture = start(case)
        entry = {
            "attempt_id": f"linux:{case_id}:s1:skills_disabled",
            "platform": "linux",
            "case_id": case_id,
            "seed": 1,
            "configuration": "skills_disabled",
            "lane": case.lane,
            "family": case.family,
            "familiarity": case.familiarity,
            "profile": case.profile,
            "task_sha256": "b" * 64,
        }
        try:
            attempt, cap_hit = _run_live_attempt(
                entry=entry,
                case=case,
                fixture=fixture,
                work_root=work_root,
                spend_cap=cap,
                dependencies=deps,
            )
            assert cap_hit is False
            assert attempt["status"] == "VERIFIED", (case_id, attempt.get("reason"))
            assert attempt["correct_end"] is True
            events = fixture.events()
            stale_events = [e for e in events if e.get("kind") == "select_stale"]
            assert bool(stale_events) is expect_stale, (case_id, events[-12:])
            assert any(e.get("kind") == "select" for e in events)
        finally:
            fixture.teardown()
