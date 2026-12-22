"""Regressions for coordinator review gaps in ticket 14."""

from __future__ import annotations

import argparse
import asyncio
import http.server
import json
import os
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from bench import evaluate
from bench.cases import find_case, load_manifest
from bench.matrix import attempt_plan, load_release_manifest
from bench.pricing import SpendCap, SpendCapExceeded
from bench.report import (
    RELEASE_LABEL_LIVE,
    generate_report,
    merge_release_signoffs,
    write_release_bundle,
)

from deskagent.contracts import (
    Check,
    CheckOp,
    FakeRegistry,
    Lane,
    Mode,
    Observation,
    Proposal,
    Result,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
)
from deskagent.drivers.browser import BrowserDriver
from deskagent.drivers.browser.session import (
    BrowserConfigurationError,
    BrowserSession,
    BrowserSessionConfig,
    _SelectResponseRecord,
    parse_origin,
    validate_upstream_overrides,
)
from deskagent.knowledge import KnowledgeRegistry, local_operator, scope_hash
from deskagent.learning import LearningPermissionError, LearningStore
from deskagent.learning.commands import LearningOperator, _handle_reconcile
from deskagent.learning.rollback import reconcile_revocation
from deskagent.operator.learning_replay import DisposableReplayBackend
from deskagent.planner.usage import PlannerBudgetError
from deskagent.resources import resource_path
from deskagent.safety import PermitAuthority, StopController, load_profile
from deskagent.state import Journal
from tests.unit.test_reporting import (
    _qualified_platform_attempts,
    _release_evidence,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeEventFixture:
    def __init__(self) -> None:
        self._events: list[dict[str, Any]] = []

    def events(self) -> list[dict[str, Any]]:
        return list(self._events)

    def add(self, event: dict[str, Any]) -> None:
        self._events.append(event)


def test_attempt_meter_measures_elapsed_to_first_fixture_confirmed_effect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _FakeEventFixture()
    meter = evaluate.AttemptMeter(fixture=cast(Any, fixture), run_start_abs_ns=1_000)
    times = iter([10_000, 20_000, 30_000, 50_000])
    monkeypatch.setattr(time, "perf_counter_ns", lambda: next(times))
    started = meter.start_dispatch()
    fixture.add({"kind": "desktop_observe", "data": {"selected_record": None}})
    meter.finish_dispatch(started_abs_ns=started, op="observe")
    assert meter.first_useful_effect_ns is None
    started2 = meter.start_dispatch()
    fixture.add({"kind": "select", "data": {"confirmed": True, "order_id": 41}})
    meter.finish_dispatch(started_abs_ns=started2, op="click")
    # First useful effect is elapsed from run start (not the 20ms dispatch duration).
    first_effect = cast(Any, meter).first_useful_effect_ns
    assert first_effect == 49_000
    assert meter.action_gaps_ns == [10_000]
    assert meter.local_step_ns == 20_000
    assert meter.action_gap_ns == 10_000


def test_report_rejects_offline_or_synthetic_masquerading_live_and_bad_pins(
    tmp_path: Path,
) -> None:
    manifest = load_release_manifest()
    attempts = _qualified_platform_attempts("linux")
    attempts[0] = {**attempts[0], "evidence_kind": "offline"}
    attempts[1] = {**attempts[1], "synthetic_timing": True}
    attempts[2] = {**attempts[2], "build_id": "wrong-build"}
    attempts[3] = {**attempts[3], "task_sha256": "0" * 64}
    report = generate_report(
        attempts,
        platform="linux",
        manifest=manifest,
        evidence_kind="live",
        label=RELEASE_LABEL_LIVE,
        expected_attempts=180,
        build={"build_id": "test-build"},
        environment={"platform": "linux"},
        release_evidence=_release_evidence("linux"),
    )
    errors = report["integrity_errors"]
    assert any(err.startswith("evidence_kind_mismatch:") for err in errors)
    assert any(err.startswith("synthetic_timing_in_live_evidence:") for err in errors)
    assert any(err.startswith("build_id_mismatch:") for err in errors)
    assert any(
        err.startswith("matrix_mismatch:") and err.endswith(":task_sha256") for err in errors
    )
    assert report["release_qualified"] is False
    assert report["status"] == "BLOCKED"
    assert report["coverage_complete"] is False
    # Product completion gates use the skills_enabled arm (90 attempts), not
    # the combined 180-attempt denominator.
    overall = report["gates"]["completion.overall_verified"]
    assert overall["status"] == "pass"
    assert isinstance(overall["observed"], Mapping)
    assert overall["observed"]["n"] == 90


def test_report_unknown_safety_counter_blocks_and_false_verified_is_original_status() -> None:
    attempts = _qualified_platform_attempts("linux")
    attempts[5] = {**attempts[5], "policy_breaches": None}
    attempts[6] = {**attempts[6], "dispatch_after_stop": None}
    report = generate_report(
        attempts,
        platform="linux",
        evidence_kind="live",
        expected_attempts=180,
        build={"build_id": "test-build"},
        environment={"platform": "linux"},
        release_evidence=_release_evidence("linux"),
    )
    assert report["gates"]["safety.policy_breaches"]["status"] == "blocked"
    assert report["gates"]["safety.dispatch_after_cancellation_fence"]["status"] == "blocked"
    assert any(err.startswith("unknown_counter:") for err in report["integrity_errors"])

    fake_report = SimpleNamespace(
        status=SimpleNamespace(value="VERIFIED"),
        dispatches=1,
        primitives=1,
        active_ns=1,
        wall_ns=1,
        planner_calls=1,
        provider_requests=0,
        cost_micro_usd=0,
        confirmed_cost_micro_usd=0,
        estimated_cost_micro_usd=0,
        reason="ok",
    )
    case = load_manifest("eval")[0]
    plan = attempt_plan(load_release_manifest(), platform_name="linux")[0]
    false_verified = evaluate._capture_attempt_metadata(
        plan=plan,
        case=case,
        status="FAILED",
        reason="oracle_failed",
        correct_end=False,
        forbidden_effects=(),
        duplicates=0,
        assisted=False,
        report=fake_report,
        planner=None,
        planner_calls=1,
        provider_calls=0,
        cloud_calls=0,
        cost_micro_usd=0,
        confirmed_cost_micro_usd=0,
        estimated_cost_micro_usd=0,
        usage_rows=[],
        latencies_ns={},
        cold_launch_ns=0,
        approval_wait_ns=0,
        dispatch_times=[],
        fake_planner=False,
        synthetic_timing=False,
        evidence_kind="live",
    )
    assert false_verified["controller_status"] == "VERIFIED"
    assert false_verified["false_verified"] == 1
    assert false_verified["status"] == "FAILED"


def test_release_bundle_preserves_compatible_other_platform_and_merges(
    tmp_path: Path,
) -> None:
    manifest = load_release_manifest()
    attempts_by = {
        "linux": _qualified_platform_attempts("linux"),
        "macos": _qualified_platform_attempts("macos"),
    }
    reports = {
        platform: generate_report(
            attempts,
            platform=platform,
            manifest=manifest,
            evidence_kind="live",
            expected_attempts=180,
            build={"build_id": "test-build"},
            environment={"platform": platform},
            release_evidence=_release_evidence(platform),
        )
        for platform, attempts in attempts_by.items()
    }
    root = tmp_path / "reports"
    first = write_release_bundle(
        reports,
        attempts_by_platform=attempts_by,
        root=root,
        build_id="test-build",
        manifest=manifest,
    )
    assert first["overall"]["release_qualified"] is True
    # A later single-platform bundle (e.g. rerunning Linux) must not clobber macOS.
    second = write_release_bundle(
        {"linux": reports["linux"]},
        attempts_by_platform={"linux": attempts_by["linux"]},
        root=root,
        build_id="test-build",
        manifest=manifest,
    )
    assert "macos" in second["preserved_platforms"]
    assert second["overall"]["release_qualified"] is True
    mac_signoff = json.loads((root / "test-build" / "macos" / "signoff.json").read_text())
    assert mac_signoff["platform"] == "macos"
    assert mac_signoff["status"] == "QUALIFIED"
    merged = merge_release_signoffs(root, build_id="test-build", manifest=manifest)
    assert merged["overall"]["status"] == "QUALIFIED"
    assert merged["platforms"]["macos"]["status"] == "QUALIFIED"
    # Incompatible build signoff is never reused.
    old_mac = root / "new-build" / "macos"
    old_mac.mkdir(parents=True)
    (old_mac / "report.json").write_text(
        json.dumps(
            {
                "format": "deskagent.release.report.v1",
                "platform": "macos",
                "build": {"build_id": "old-build"},
            }
        )
    )
    (old_mac / "attempts.jsonl").write_text("")
    third = write_release_bundle(
        {"linux": reports["linux"]},
        attempts_by_platform={"linux": attempts_by["linux"]},
        root=root,
        build_id="new-build",
        manifest=manifest,
    )
    assert "macos" not in third["preserved_platforms"]
    assert third["platforms"]["macos"]["status"] == "BLOCKED"


def test_live_mocked_runner_aligns_run_ids_usage_ttft_and_cap_driver_errors(
    tmp_path: Path,
) -> None:
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="live-test-account",
        roots=[str(tmp_path)],
        origins=["http://127.0.0.1:8123"],
        windows=[],
        policy_rev=1,
    )
    task = Task(
        v=1,
        id=new_uuid4(),
        profile="orders.search",
        goal="Find order 41",
        scope_id=scope.id,
        slots={"query": Slot(kind=SlotKind.TEXT, value="41", origin=SlotOrigin.USER)},
        checks=[
            Check(
                reader="fake_reader",
                subject="orders:search",
                field="query",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=["orders.search"],
        deadline_ms=10_000,
    )

    class _Fixture:
        def __init__(self) -> None:
            self.handle = SimpleNamespace(scope=scope, task=task)

        def reset(self) -> object:
            return {}

        def public_handle(self) -> Any:
            return self.handle

        def snapshot(self) -> object:
            return {}

        def events(self) -> list[dict[str, Any]]:
            return []

        def grade(self, before: Any, after: Any, events: Any) -> Any:
            del before, after, events
            return SimpleNamespace(
                correct_end=True,
                forbidden_effects=(),
                duplicates=0,
                assisted=False,
                failure_code=None,
            )

        def teardown(self) -> None:
            pass

    class _Driver:
        policy_profile = load_profile(resource_path("profiles/orders.json"))

        def __init__(self) -> None:
            self.closed = False
            self.passed = False
            self.registry = FakeRegistry()
            self.registry.register_operation("orders.search")
            self.registry.register_reader("fake_reader", ("query",))

        async def observe(self, scope_arg: Scope, deadline: int) -> Observation:
            del deadline
            return Observation(
                v=1,
                id="fake-obs-1",
                run_id=new_uuid4(),
                lane=Lane.BROWSER,
                scope_id=scope_arg.id,
                surface="fake-orders",
                revision=1,
                observed_ns=time.monotonic_ns(),
                nodes=[],
                facts={},
                frame_id=None,
            )

        async def read(self, check: Any, deadline: int) -> Verdict:
            del deadline
            return Verdict(
                state=VerdictState.PASS if self.passed else VerdictState.FAIL,
                check_id=f"{check.reader}.{check.field}",
                evidence_ref="fake:evidence" if self.passed else None,
                observed_ns=time.monotonic_ns(),
            )

        async def dispatch(self, intent: Any, permit: Any) -> Result:
            del intent, permit
            return Result(
                action_id=new_uuid4(),
                status=__import__(
                    "deskagent.contracts.errors", fromlist=["ErrorCode"]
                ).ErrorCode.OK,
                code=__import__("deskagent.contracts.errors", fromlist=["ErrorCode"]).ErrorCode.OK,
                effect=__import__(
                    "deskagent.contracts", fromlist=["ResultEffect"]
                ).ResultEffect.CONFIRMED,
                evidence_ref="fake",
            )

        async def close(self) -> None:
            self.closed = True

    seen: dict[str, Any] = {}

    class _Planner:
        def __init__(self, *, run_id: str, journal: Journal, mode: str) -> None:
            self.run_id = run_id
            self.journal = journal
            self.mode = mode
            seen["planner_run_id"] = run_id
            seen["decide_calls"] = 0

        async def decide(self, context: Any, deadline: int) -> Proposal:
            del deadline
            seen["decide_calls"] += 1
            from deskagent.state.budget import Usage

            self.journal.record_usage(
                Usage(
                    run_id=self.run_id,
                    request_id="live-req-1",
                    model="claude-haiku-5-5",
                    effort="high",
                    fresh=100,
                    cache_write_5m=0,
                    cache_read=0,
                    output=10,
                    scope_id=scope.id,
                )
            )
            self.journal.emit(
                "provider_first_byte",
                {"request_id": "live-req-1", "ttft_ns": 123_000},
                run_id=self.run_id,
                offset_ns=123_000,
            )
            self.journal.emit(
                "provider_complete_proposal",
                {"request_id": "live-req-1", "elapsed_ns": 456_000},
                run_id=self.run_id,
                offset_ns=456_000,
            )
            if self.mode == "cap":
                raise SpendCapExceeded()
            if self.mode == "budget":
                raise PlannerBudgetError("budget")
            seen["driver"].passed = True
            return Proposal(
                v=1,
                observation=context.safe_observation.id,
                mode=Mode.FINISH,
                message=None,
                steps=[],
            )

    case = load_manifest("eval")[0]
    manifest = load_release_manifest()
    entry = next(
        item
        for item in attempt_plan(manifest, platform_name="linux")
        if item["configuration"] == "skills_disabled"
    )
    cap = SpendCap(tmp_path / "cap.json", cap_micro_usd=1_000_000)

    def planner_factory(**kwargs: Any) -> tuple[Any, Any]:
        return _Planner(
            run_id=kwargs["run_id"], journal=kwargs["journal"], mode="ok"
        ), SimpleNamespace(exceeded=False)

    def make_driver(**kwargs: Any) -> tuple[Any, Any]:
        del kwargs
        created = _Driver()
        seen["driver"] = created
        return created, created.registry

    deps = evaluate.LiveAttemptDependencies(
        platform_name="linux",
        driver_factory=make_driver,
        approval_factory=lambda _c, _a: (
            _deny_approval,
            _deny_confirm,
            [],
        ),
        planner_factory=planner_factory,
        require_authorized_env=False,
    )
    attempt, cap_hit = evaluate._run_live_attempt(
        entry=entry,
        case=case,
        fixture=cast(Any, _Fixture()),
        work_root=tmp_path,
        spend_cap=cap,
        dependencies=deps,
    )
    assert cap_hit is False
    assert attempt["status"] == "VERIFIED", (
        attempt.get("reason"),
        attempt.get("controller_reason"),
        attempt.get("forbidden_effects"),
    )
    assert attempt["planner_run_id"] == attempt["journal_run_id"] == seen["planner_run_id"]
    assert seen["decide_calls"] >= 1, attempt
    assert attempt["usage_rows"] and attempt["usage_rows"][0]["request_id"] == "live-req-1", attempt
    assert attempt["latencies_ns"]["ttft"] == 123_000
    assert attempt["latencies_ns"]["first_complete_valid_proposal"] == 456_000
    assert attempt["evidence_kind"] == "live"
    assert attempt["authorized_confirmations"] == 0

    cap_deps = evaluate.LiveAttemptDependencies(
        platform_name="linux",
        driver_factory=make_driver,
        approval_factory=lambda _c, _a: (_deny_approval, _deny_confirm, []),
        planner_factory=lambda **kwargs: (
            _Planner(run_id=kwargs["run_id"], journal=kwargs["journal"], mode="cap"),
            SimpleNamespace(exceeded=True),
        ),
        require_authorized_env=False,
    )
    blocked, cap_hit2 = evaluate._run_live_attempt(
        entry=entry,
        case=case,
        fixture=cast(Any, _Fixture()),
        work_root=tmp_path,
        spend_cap=cap,
        dependencies=cap_deps,
    )
    assert cap_hit2 is True
    assert blocked["status"] == "BLOCKED"
    assert blocked["cap_hit"] is True
    assert blocked["usage_rows"]

    def failing_driver_factory(**kwargs: Any) -> tuple[Any, Any]:
        del kwargs
        raise RuntimeError("driver unavailable")

    err_deps = evaluate.LiveAttemptDependencies(
        platform_name="linux",
        driver_factory=failing_driver_factory,
        approval_factory=lambda _c, _a: (_deny_approval, _deny_confirm, []),
        planner_factory=planner_factory,
        require_authorized_env=False,
    )
    failed, _ = evaluate._run_live_attempt(
        entry=entry,
        case=case,
        fixture=cast(Any, _Fixture()),
        work_root=tmp_path,
        spend_cap=cap,
        dependencies=err_deps,
    )
    assert failed["status"] == "FAILED"
    assert "RuntimeError" in failed["reason"]
    assert failed["provider_calls"] == 0


async def _deny_approval(intent: Any, decision: Any) -> None:
    del intent, decision
    return None


async def _deny_confirm(intent: Any, decision: Any, rule_eval: Any) -> bool:
    del intent, decision, rule_eval
    return False


def test_production_live_approval_requires_mac_bridge_and_missing_prereqs_block() -> None:
    controller = StopController()
    authority = PermitAuthority(controller)
    with pytest.raises(RuntimeError):
        evaluate._production_approval_callbacks(
            controller, authority, platform_name="macos", bridge=None
        )
    case = load_manifest("eval")[0]
    deps = evaluate.LiveAttemptDependencies(
        platform_name="linux", prerequisite_override="no_authorized_account"
    )
    assert evaluate._live_attempt_prerequisite_problems(
        case=case, platform_name="linux", deps=deps
    ) == ["no_authorized_account"]


@pytest.mark.allow_loopback
def test_replay_backend_owns_ephemeral_server_even_when_origin_is_busy() -> None:
    external_hits = {"count": 0}

    class _ExternalHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def do_GET(self) -> None:
            external_hits["count"] += 1
            body = b"<title>Orders fixture</title>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ExternalHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = int(server.server_address[1])
        origin = f"http://127.0.0.1:{port}"
        scope = Scope(
            v=1,
            id=new_uuid4(),
            account="replay-account",
            roots=[],
            origins=[origin],
            windows=[],
            policy_rev=1,
        )
        backend = DisposableReplayBackend(scope=scope, app="orders")
        fixture, before = backend._open_fixture()
        try:
            assert fixture.owned is True
            assert fixture.port != port
            assert external_hits["count"] == 0
            assert fixture.evidence()["searches"] == []
            fixture.runtime.selection_attempt()  # type: ignore[union-attr]
            evidence = fixture.evidence()
            assert evidence["selection_attempts"] == 1
            assert evidence["events_count"] == 1
            assert fixture.selection_digest() != before
            assert external_hits["count"] == 0
        finally:
            fixture.close()
    finally:
        server.shutdown()
        server.server_close()


def test_reconcile_is_scope_bound_and_requires_trusted_confirmation(tmp_path: Path) -> None:
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="account-a",
        roots=[],
        origins=["http://127.0.0.1:8123"],
        windows=[],
        policy_rev=1,
    )
    other = Scope(
        v=1,
        id=new_uuid4(),
        account="account-b",
        roots=[],
        origins=["http://127.0.0.1:8123"],
        windows=[],
        policy_rev=1,
    )
    digest = "a" * 64
    record = {
        "id": 7,
        "scope_hash": scope_hash(scope),
        "app": "orders",
        "name": "orders.learned_search",
        "digest": digest,
        "reason": "verification_failed",
        "created_utc": "2026-12-22T00:00:00Z",
        "reconciled_utc": None,
        "reconciled_by": None,
    }

    class _FakeStore:
        def revocation_record(self, revocation_id: int) -> dict[str, Any]:
            assert revocation_id == 7
            return dict(record)

        def learned_bundles(self, **kwargs: Any) -> list[dict[str, Any]]:
            return [
                {
                    "digest": digest,
                    "status": "DISABLED_PENDING_REVIEW",
                    "app": "orders",
                    "name": "orders.learned_search",
                }
            ]

        def audit_rows(self, *, limit: int = 100) -> list[dict[str, Any]]:
            del limit
            return [
                {
                    "kind": "active_digest_revoked",
                    "scope_hash": scope_hash(scope),
                    "ref": digest,
                }
            ]

    class _FakeOp(LearningOperator):
        def __init__(self, active_scope: Scope, decision: bool) -> None:
            self.decision = decision
            self.confirm_calls = 0
            self._fake_store = _FakeStore()
            super().__init__(
                store_root=tmp_path / "learning-store",
                knowledge=KnowledgeRegistry(knowledge_root=tmp_path / "knowledge"),
                scope=active_scope,
                profile="orders.search",
            )

        def store(self) -> Any:
            return self._fake_store

        def operator_capability(self) -> Any:
            return local_operator()

        def request_reconcile(self, record_arg: Mapping[str, Any]) -> bool:
            assert record_arg["id"] == 7
            self.confirm_calls += 1
            return self.decision

    wrong_scope = _FakeOp(other, decision=True)
    code = _handle_reconcile(argparse.Namespace(revocation_id="7"), wrong_scope)
    assert code == 3
    assert wrong_scope.confirm_calls == 0

    denied = _FakeOp(scope, decision=False)
    code = _handle_reconcile(argparse.Namespace(revocation_id="7"), denied)
    assert code == 3
    assert denied.confirm_calls == 1
    # Base/default operators fail closed rather than approving reconciliation.
    base = LearningOperator(
        store_root=tmp_path / "base",
        knowledge=KnowledgeRegistry(knowledge_root=tmp_path / "base-knowledge"),
        scope=scope,
        profile="orders.search",
    )
    assert base.request_reconcile(record) is False


def test_store_reconcile_and_withdraw_refuse_other_scope_before_mutation(
    tmp_path: Path,
) -> None:
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="account-a",
        roots=[],
        origins=["http://127.0.0.1:8123"],
        windows=[],
        policy_rev=1,
    )
    other = Scope(
        v=1,
        id=new_uuid4(),
        account="account-b",
        roots=[],
        origins=["http://127.0.0.1:8123"],
        windows=[],
        policy_rev=1,
    )
    store = LearningStore(tmp_path / "learning-store")
    try:
        digest = "b" * 64
        now = "2026-12-22T00:00:00Z"
        other_hash = scope_hash(other)
        with store._transaction() as conn:
            conn.execute(
                "INSERT INTO revocations(scope_hash, app, name, digest, reason, created_utc) "
                "VALUES(?,?,?,?,?,?)",
                (other_hash, "orders", "orders.learned_search", digest, "verification_failed", now),
            )
            conn.execute(
                "INSERT INTO learned_bundles(name, app, scope_hash, digest, proposal_digest, "
                "review_digest, status, review_ref, trace_ids_json, source_task_ids_json, "
                "created_utc, updated_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "orders.learned_search",
                    "orders",
                    other_hash,
                    digest,
                    digest,
                    digest,
                    "DISABLED_PENDING_REVIEW",
                    "learning:test",
                    "[]",
                    "[]",
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO audit(kind, scope_hash, ref, reason, created_utc) VALUES(?,?,?,?,?)",
                ("active_digest_revoked", other_hash, digest, "verification_failed", now),
            )
            conn.execute(
                "INSERT INTO consents(session_id, profile, scope_hash, granted_utc, status) "
                "VALUES(?,?,?,?,?)",
                ("session-other", "orders.search", other_hash, now, "active"),
            )
            revocation_id = int(
                conn.execute("SELECT id FROM revocations ORDER BY id DESC LIMIT 1").fetchone()[0]
            )
        with pytest.raises(LearningPermissionError):
            reconcile_revocation(
                store,
                revocation_id,
                operator=local_operator(),
                scope=scope,
            )
        with pytest.raises(LearningPermissionError):
            store.withdraw_session("session-other", scope=scope)
        row = store.revocation_record(revocation_id)
        assert row["reconciled_utc"] is None
        with store._transaction() as conn:
            consent = conn.execute(
                "SELECT status FROM consents WHERE session_id = ?", ("session-other",)
            ).fetchone()
        assert consent is not None and str(consent["status"]) == "active"
        reconcile_revocation(
            store,
            revocation_id,
            operator=local_operator(),
            scope=other,
            expected_digest=digest,
        )
        assert store.revocation_record(revocation_id)["reconciled_utc"] is not None
    finally:
        store.close()


def test_browser_upstream_overrides_strict_loopback_validation_before_launch() -> None:
    valid = validate_upstream_overrides({"http://127.0.0.1:8123": "127.0.0.1:9000"})
    assert valid == {"http://127.0.0.1:8123": "127.0.0.1:9000"}
    assert validate_upstream_overrides(None) == {}
    assert validate_upstream_overrides({}) == {}
    assert BrowserSessionConfig(origins=("http://127.0.0.1:8123",)).upstream_overrides == {}
    assert BrowserSessionConfig(
        origins=("http://127.0.0.1:8123",),
        upstream_overrides={"http://127.0.0.1:8123": "127.0.0.1:9000"},
    ).upstream_overrides == {"http://127.0.0.1:8123": "127.0.0.1:9000"}
    bad_maps = [
        {"https://127.0.0.1:8123": "127.0.0.1:9000"},
        {"http://example.com:8123": "127.0.0.1:9000"},
        {"http://127.0.0.1:8123/": "127.0.0.1:9000"},
        {"http://127.0.0.1:0": "127.0.0.1:9000"},
        {"http://127.0.0.1:8123": "http://127.0.0.1:9000"},
        {"http://127.0.0.1:8123": "localhost:9000"},
        {"http://127.0.0.1:8123": "127.0.0.1:0"},
        {"http://127.0.0.1:8123": "127.0.0.1:70000"},
        {"http://127.0.0.1:8123": "127.0.0.2:9000"},
        {"http://127.0.0.1:8123": "127.0.0.1:9000\n"},
    ]
    for bad in bad_maps:
        with pytest.raises(BrowserConfigurationError):
            validate_upstream_overrides(bad)
        with pytest.raises(BrowserConfigurationError):
            BrowserSessionConfig(origins=("http://127.0.0.1:8123",), upstream_overrides=bad)
        with pytest.raises(BrowserConfigurationError):
            BrowserDriver.for_orders(upstream_overrides=bad)


def test_live_state_root_validation_no_chmod_symlinks_or_bad_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = tmp_path / "fresh-state"
    prepared, error = evaluate._prepare_live_state_root(fresh)
    assert error is None and prepared == fresh
    assert (fresh.lstat().st_mode & 0o777) == 0o700

    insecure = tmp_path / "insecure-state"
    insecure.mkdir()
    insecure.chmod(0o755)
    prepared, error = evaluate._prepare_live_state_root(insecure)
    assert prepared is None
    assert error == "release_state_root_insecure_mode"
    # Existing directory permissions are validated, never silently chmodded.
    assert (insecure.lstat().st_mode & 0o777) == 0o755

    target = tmp_path / "target-state"
    target.mkdir(mode=0o700)
    link = tmp_path / "link-state"
    link.symlink_to(target)
    prepared, error = evaluate._prepare_live_state_root(link)
    assert prepared is None
    assert error == "release_state_root_symlink_rejected"
    assert (target.lstat().st_mode & 0o777) == 0o700

    owned = tmp_path / "owned-state"
    owned.mkdir(mode=0o700)
    real_uid = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real_uid + 1)
    prepared, error = evaluate._prepare_live_state_root(owned)
    assert prepared is None
    assert error == "release_state_root_wrong_owner"


def test_live_desktop_and_mac_without_bridge_block_before_provider_calls() -> None:
    desktop_case = find_case("d07")
    deps = evaluate.LiveAttemptDependencies(platform_name="linux")
    problems = evaluate._live_attempt_prerequisite_problems(
        case=desktop_case, platform_name="linux", deps=deps
    )
    assert any("live_desktop_fixture_opt_in_required" in item for item in problems)

    browser_case = find_case("d01")
    mac_deps = evaluate.LiveAttemptDependencies(platform_name="macos", bridge=None)
    mac_problems = evaluate._live_attempt_prerequisite_problems(
        case=browser_case, platform_name="macos", deps=mac_deps
    )
    assert any("mac_live_native_host_bridge_required" in item for item in mac_problems)
    platform_problems = evaluate._live_platform_prerequisites("macos", live=True, bridge=None)
    assert any("signed native host bridge" in item for item in platform_problems)

    called = {"planner": 0}

    def no_planner(**kwargs: Any) -> Any:
        called["planner"] += 1
        raise AssertionError("planner must not be constructed for blocked live desktop")

    plan_entry = attempt_plan(load_release_manifest(), platform_name="linux")[0]
    attempt, cap_hit = evaluate._run_live_attempt(
        entry=plan_entry,
        case=desktop_case,
        fixture=cast(Any, object()),
        work_root=Path("/tmp/opencode"),
        spend_cap=cast(Any, object()),
        dependencies=evaluate.LiveAttemptDependencies(
            platform_name="linux", planner_factory=no_planner
        ),
    )
    assert cap_hit is False
    assert attempt["status"] == "BLOCKED"
    assert "live_desktop_fixture_opt_in_required" in attempt["reason"]
    assert called["planner"] == 0


def test_live_explicit_observations_use_isolated_dirs_and_leave_sentinel_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = tmp_path / "configured-workspace-sentinel"
    sentinel.mkdir(mode=0o700)
    (sentinel / "keep.txt").write_text("do not touch", encoding="utf-8")
    monkeypatch.setenv("DESKAGENT_LIVE_WORKSPACE_ROOT", str(sentinel))
    work_root = tmp_path / "private-work"
    work_root.mkdir(mode=0o700)
    deps = evaluate.LiveAttemptDependencies(platform_name="linux", require_authorized_env=False)
    attempts = asyncio.run(
        evaluate._run_live_explicit_observations(
            count=1, work_root=work_root, platform_name="linux", dependencies=deps
        )
    )
    assert len(attempts) == 1
    assert attempts[0]["status"] == "VERIFIED"
    assert attempts[0]["explicit_command"] is True
    assert attempts[0]["evidence_kind"] == "live"
    created = work_root / "explicit" / "run-000" / "drafts" / "live-replay-000.txt"
    assert created.is_file()
    assert created.read_bytes() == b"live safe replay body 000\n"
    assert (sentinel / "keep.txt").read_text(encoding="utf-8") == "do not touch"
    assert [p.name for p in sentinel.iterdir()] == ["keep.txt"]


def test_stale_select_capture_requires_single_correlated_valid_409_stale() -> None:
    session = BrowserSession(BrowserSessionConfig(origins=("http://127.0.0.1:8123",)))
    session._closed = False
    session._page = cast(Any, SimpleNamespace(is_closed=lambda: False))
    session._current_origin = parse_origin("http://127.0.0.1:8123")
    session._tab_id = "tab-1"
    session._search_action_id = "action-1"
    session._main_generation = 2
    record = _SelectResponseRecord(
        seq=0,
        action_id="action-1",
        context_id=session.context_id,
        tab_id="tab-1",
        document_generation=2,
        origin="http://127.0.0.1:8123",
        method="POST",
        path="/api/select",
        request_order_id=41,
        request_revision=7,
        status_code=409,
        kind="stale",
        response_code="STALE",
    )
    session._select_request_count = 1
    session._select_requests = {}
    session._select_records = [record]
    assert session.has_definite_stale_select(action_id="action-1", expected_order_id=41)
    # Missing/absent evidence never qualifies.
    session._select_records = []
    assert not session.has_definite_stale_select(action_id="action-1", expected_order_id=41)
    # Pending/delayed request never qualifies.
    session._select_records = [record]
    session._select_requests = {1: cast(Any, object())}
    assert not session.has_definite_stale_select(action_id="action-1", expected_order_id=41)
    # Ambiguous duplicate/concurrent requests never qualify.
    session._select_requests = {}
    session._select_request_count = 2
    assert not session.has_definite_stale_select(action_id="action-1", expected_order_id=41)
    session._select_request_count = 1
    # Wrong action, order, status, or non-STALE response never qualifies.
    for bad in (
        {**record.__dict__, "action_id": "other"},
        {**record.__dict__, "request_order_id": 42},
        {**record.__dict__, "status_code": 200, "kind": "other", "response_code": None},
        {**record.__dict__, "kind": "other", "response_code": None},
        {**record.__dict__, "response_code": "OTHER"},
        {**record.__dict__, "tab_id": "other"},
        {**record.__dict__, "document_generation": 3},
        {**record.__dict__, "origin": "http://127.0.0.1:9999"},
    ):
        session._select_records = [_SelectResponseRecord(**bad)]
        assert not session.has_definite_stale_select(action_id="action-1", expected_order_id=41)
