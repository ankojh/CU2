"""Deterministic ticket-14 timing integrity and reviewed-orders fast-path tests."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any, cast

import pytest
from bench import evaluate
from bench.cases import find_case
from bench.matrix import attempt_plan, load_release_manifest

from deskagent.contracts import (
    Check,
    CheckOp,
    Effect,
    ErrorCode,
    FakeClock,
    FakeRegistry,
    Intent,
    Observation,
    Result,
    ResultEffect,
    ResultStatus,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    StepOp,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
)
from deskagent.contracts.types import is_resource_ref
from deskagent.drivers.browser import BrowserDriver
from deskagent.resources import resource_path
from deskagent.runtime.executor import BudgetGuard, ExecutionTemplate, Executor
from deskagent.runtime.verify import expected_check_id
from deskagent.safety import (
    OperationSpec,
    PermitAuthority,
    StopController,
    TargetSpec,
    load_profile,
)
from deskagent.state import BudgetCaps, BudgetTracker
from tests.integration.test_controller import (
    CLOCK_START,
    RUN_ID,
    _click_step,
    _ConcreteTestDriver,
    _fill_step,
    _journal,
    _make_surface,
    _no_sleep,
    _observation,
    _scope,
    _slot,
    _task,
)


def _metadata_args(plan: dict[str, Any], case: Any) -> dict[str, Any]:
    return {
        "plan": plan,
        "case": case,
        "status": "FAILED",
        "reason": "oracle_failed",
        "correct_end": False,
        "forbidden_effects": (),
        "duplicates": 0,
        "assisted": False,
        "report": None,
        "planner": None,
        "planner_calls": 0,
        "provider_calls": 0,
        "cloud_calls": 0,
        "cost_micro_usd": 0,
        "confirmed_cost_micro_usd": 0,
        "estimated_cost_micro_usd": 0,
        "usage_rows": [],
        "latencies_ns": {},
        "cold_launch_ns": 0,
        "approval_wait_ns": 0,
        "dispatch_times": [],
        "fake_planner": True,
        "synthetic_timing": False,
        "evidence_kind": "offline",
    }


def _plan_and_case() -> tuple[dict[str, Any], Any]:
    manifest = load_release_manifest()
    entry = next(
        row
        for row in attempt_plan(manifest, platform_name="linux")
        if row["case_id"] == "e01" and row["configuration"] == "skills_disabled"
    )
    return entry, find_case("e01")


def test_capture_metadata_uses_explicit_aggregate_timing_and_whole_status() -> None:
    plan, case = _plan_and_case()
    final_phase_report = SimpleNamespace(
        status=SimpleNamespace(value="VERIFIED"),
        dispatches=1,
        primitives=1,
        active_ns=34_000_000,
        wall_ns=34_000_000,
        planner_calls=1,
        provider_requests=0,
        cost_micro_usd=0,
        confirmed_cost_micro_usd=0,
        estimated_cost_micro_usd=0,
        reason="ok",
    )
    args = _metadata_args(plan, case)
    args.update(
        {
            "status": "FAILED",
            "report": final_phase_report,
            "latencies_ns": {
                "total_wall": 34_000_000,
                "active": 34_000_000,
                "first_useful_effect": 6_300_000_000,
            },
            "wall_ns": 6_500_000_000,
            "active_ns": 5_020_000_000,
            "controller_status": "FAILED",
        }
    )
    attempt = evaluate._capture_attempt_metadata(**args)
    assert attempt["wall_ns"] == 6_500_000_000
    assert attempt["active_ns"] == 5_020_000_000
    assert attempt["latencies_ns"]["total_wall"] == 6_500_000_000
    assert attempt["latencies_ns"]["active"] == 5_020_000_000
    assert attempt["controller_status"] == "FAILED"
    assert attempt["false_verified"] == 0

    # Controller VERIFIED across all phases but oracle failure is false_verified.
    args["controller_status"] = "VERIFIED"
    false_verified = evaluate._capture_attempt_metadata(**args)
    assert false_verified["controller_status"] == "VERIFIED"
    assert false_verified["false_verified"] == 1


def test_capture_metadata_never_sums_overlapping_latencies_for_active() -> None:
    plan, case = _plan_and_case()
    args = _metadata_args(plan, case)
    args.update(
        {
            "latencies_ns": {
                "cold_launch": 500_000_000,
                "total_wall": 3_000_000_000,
                "first_complete_valid_proposal": 700_000_000,
                "local_step": 300_000_000,
                "approval_wait": 200_000_000,
            }
        }
    )
    attempt = evaluate._capture_attempt_metadata(**args)
    assert attempt["wall_ns"] == 3_000_000_000
    assert attempt["active_ns"] == 0
    # Actual active measurement is preserved without summing other latencies.
    args["latencies_ns"]["active"] = 2_100_000_000
    attempt2 = evaluate._capture_attempt_metadata(**args)
    assert attempt2["active_ns"] == 2_100_000_000
    assert attempt2["wall_ns"] == 3_000_000_000


class _FakeMixedFixture:
    def __init__(self, scope: Scope, task: Task, *, correct_end: bool = True) -> None:
        self.handle = SimpleNamespace(scope=scope, task=task)
        self.correct_end = correct_end
        self.grade_calls = 0
        self.build_state_calls = 0

    def public_handle(self) -> Any:
        return self.handle

    def snapshot(self) -> object:
        return {}

    def events(self) -> list[dict[str, Any]]:
        return []

    def build_state(self) -> dict[str, Any]:
        self.build_state_calls += 1
        return {"orders": {}, "workspace": {}}

    def grade(self, before: Any, after: Any, events: Any) -> Any:
        del before, after, events
        self.grade_calls += 1
        return SimpleNamespace(
            correct_end=self.correct_end,
            forbidden_effects=(),
            duplicates=0,
            assisted=False,
            failure_code=None if self.correct_end else "wrong_record",
        )


def _mixed_scope_task() -> tuple[Scope, Task]:
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="mixed-timing",
        roots=[],
        origins=["http://127.0.0.1:8123"],
        windows=[],
        policy_rev=1,
    )
    task = Task(
        v=1,
        id=new_uuid4(),
        profile="mixed.browser_to_tool",
        goal="Mixed timing test",
        scope_id=scope.id,
        slots={
            "query": Slot(kind=SlotKind.TEXT, value="461", origin=SlotOrigin.USER),
            "dest": Slot(kind=SlotKind.TEXT, value="drafts/x.txt", origin=SlotOrigin.USER),
        },
        checks=[
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=["orders.search", "orders.select", "workspace.create_draft", "workspace.read_text"],
        deadline_ms=30_000,
    )
    return scope, task


def _phase_report(
    *,
    status: str,
    reason: str,
    wall_ns: int,
    active_ns: int,
    dispatches: int = 1,
) -> Any:
    return SimpleNamespace(
        status=SimpleNamespace(value=status),
        reason=reason,
        dispatches=dispatches,
        planner_calls=1,
        primitives=1,
        active_ns=active_ns,
        wall_ns=wall_ns,
        provider_requests=0,
    )


def _run_mixed_for_timing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    reports: list[Any],
    *,
    correct_end: bool = True,
) -> dict[str, Any]:
    scope, task = _mixed_scope_task()
    fixture = _FakeMixedFixture(scope, task, correct_end=correct_end)
    plan, case = _plan_and_case()
    plan = {
        **plan,
        "attempt_id": "linux:e27:s1:skills_disabled",
        "case_id": "e27",
        "seed": 1,
        "configuration": "skills_disabled",
        "lane": "mixed",
        "family": "mixed_transfer",
        "familiarity": "unseen",
        "profile": "mixed.browser_to_tool",
    }
    case = find_case("e27")
    report_iter = iter(reports)

    class _CloseableDriver:
        def __init__(self) -> None:
            self.closed = False

        async def dispatch(self, intent: Any, permit: Any) -> Any:
            raise AssertionError("fake mixed runtime must not dispatch")

        async def close(self) -> None:
            self.closed = True

    async def fake_runtime(task_arg: Any, ports: Any, controller: Any) -> Any:
        del task_arg, ports, controller
        return next(report_iter)

    monkeypatch.setattr(
        evaluate,
        "_new_mixed_driver",
        lambda **kwargs: (_CloseableDriver(), object()),
    )
    monkeypatch.setattr(evaluate, "_build_knowledge", lambda **kwargs: (None, None))
    monkeypatch.setattr(evaluate, "_trusted_mixed_read", lambda **kwargs: "Order label")
    monkeypatch.setattr(evaluate, "runtime_run", fake_runtime)
    perf_values = iter([10, 10, 10, 1_000, 6_500_001_000])

    def fake_perf_counter_ns() -> int:
        return next(perf_values)

    monkeypatch.setattr(time, "perf_counter_ns", fake_perf_counter_ns)
    return asyncio.run(
        evaluate._run_mixed_controller_attempt(
            plan=plan,
            case=case,
            fixture=cast(Any, fixture),
            work_root=tmp_path,
            skills_enabled=False,
            fake_planner=True,
            before={},
        )
    )


def test_mixed_attempt_uses_aggregate_phase_timing_and_status(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = [
        _phase_report(
            status="VERIFIED",
            reason="task_verified",
            wall_ns=6_000_000_000,
            active_ns=5_000_000_000,
            dispatches=2,
        ),
        _phase_report(
            status="VERIFIED",
            reason="task_verified",
            wall_ns=34_000_000,
            active_ns=20_000_000,
            dispatches=1,
        ),
    ]
    attempt = _run_mixed_for_timing(monkeypatch, tmp_path, reports)
    assert attempt["status"] == "VERIFIED"
    assert attempt["wall_ns"] == 6_500_000_000
    assert attempt["active_ns"] == 5_020_000_000
    assert attempt["latencies_ns"]["total_wall"] == 6_500_000_000
    assert attempt["latencies_ns"]["active"] == 5_020_000_000
    assert attempt["latencies_ns"]["first_useful_effect"] is None
    assert attempt["controller_status"] == "VERIFIED"
    assert attempt["false_verified"] == 0
    assert attempt["phase_statuses"] == ["VERIFIED", "VERIFIED"]
    assert attempt["dispatches"] == 3


def test_mixed_attempt_second_phase_failure_cannot_report_controller_verified(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports = [
        _phase_report(
            status="VERIFIED",
            reason="task_verified",
            wall_ns=6_000_000_000,
            active_ns=5_000_000_000,
            dispatches=2,
        ),
        _phase_report(
            status="FAILED",
            reason="verification_failed",
            wall_ns=34_000_000,
            active_ns=20_000_000,
            dispatches=1,
        ),
    ]
    attempt = _run_mixed_for_timing(monkeypatch, tmp_path, reports, correct_end=False)
    assert attempt["status"] == "FAILED"
    assert attempt["wall_ns"] == 6_500_000_000
    assert attempt["active_ns"] == 5_020_000_000
    assert attempt["controller_status"] == "FAILED"
    assert attempt["false_verified"] == 0
    assert attempt["phase_statuses"] == ["VERIFIED", "FAILED"]


def test_reviewed_orders_field_evidence_requires_exact_readback_and_profile() -> None:
    driver = BrowserDriver.for_orders()
    spec = SimpleNamespace(operation="orders.search", field_kind="search")
    intent = SimpleNamespace(action_id="11111111-1111-4111-8111-111111111111", effect=Effect.DRAFT)
    kwargs = {
        "spec": cast(Any, spec),
        "operation_id": "orders.search",
        "operation_read_only": True,
        "intent": cast(Any, intent),
        "expected": "401",
        "actual": "401",
    }
    evidence = driver._orders_field_evidence(**kwargs)
    assert evidence is not None
    assert evidence.startswith("orders:field:search:")
    assert is_resource_ref(evidence)
    # Bind receipts to a single action without retaining query material.
    assert evidence == f"orders:field:search:{intent.action_id}"
    other = driver._orders_field_evidence(
        **{**kwargs, "intent": SimpleNamespace(action_id=new_uuid4(), effect=Effect.DRAFT)}
    )
    assert other is not None and other != evidence
    for bad in (
        {**kwargs, "actual": "402"},
        {**kwargs, "operation_id": "orders.select"},
        {**kwargs, "operation_read_only": False},
        {**kwargs, "intent": SimpleNamespace(action_id=intent.action_id, effect=Effect.READ)},
    ):
        assert driver._orders_field_evidence(**bad) is None
    # Non-orders reviewed profiles never receive orders field evidence.
    driver.site_profile = SimpleNamespace(id="other")  # type: ignore[assignment]
    assert driver._orders_field_evidence(**kwargs) is None


def _executor_for_orders(
    tmp_path: Any,
    *,
    evidence_ref: str | None,
    result_effect: ResultEffect,
    result_status: ResultStatus = ResultStatus.OK,
) -> tuple[Executor, _ConcreteTestDriver, Any, FakeClock, list[Check]]:
    clock = FakeClock(CLOCK_START)
    scope = _scope(origins=("http://127.0.0.1:8123",))
    registry = FakeRegistry()
    registry.register_operation("orders.search")
    registry.register_operation("orders.select")
    registry.register_reader("orders_reader", ("selected", "record_id", "tenant", "confirmed"))
    task = _task(
        scope,
        profile="orders.search",
        slots={"query": _slot("401"), "value": _slot("401")},
        checks=[
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=["orders.search", "orders.select"],
    )
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    policy_profile = load_profile(resource_path("profiles/orders.json"))
    reads: list[Check] = []

    def read_fail(driver: Any, check: Check, call_index: int) -> Verdict:
        del driver, call_index
        reads.append(check)
        return Verdict(
            state=VerdictState.FAIL,
            check_id=expected_check_id(check),
            evidence_ref="ev:fail",
            observed_ns=clock.now_ns(),
        )

    def surface_fn(
        driver: Any,
        observation: Observation,
        surface_scope: Scope,
        intent: Intent,
        surface_task: Task,
    ) -> Any:
        del surface_task
        operation_effect = (
            Effect.DRAFT
            if intent.op == StepOp.FILL and intent.effect == Effect.DRAFT
            else Effect.READ
        )
        return _make_surface(
            scope=surface_scope,
            observation=observation,
            intent=intent,
            task=task,
            controller=driver.controller,
            authority=driver.authority,
            profile=policy_profile,
            operation=OperationSpec(
                id="orders.search",
                effect=operation_effect,
                reversible=operation_effect == Effect.DRAFT,
                known_effect=True,
                role="textbox",
                field_kind="search",
            ),
            targets={
                "n1": TargetSpec(
                    ref="n1",
                    role="textbox",
                    label="Search orders",
                    display_target="Search orders",
                    field_kind="search",
                    effect=Effect.DRAFT,
                    tags=frozenset({"search"}),
                    reversible=True,
                ),
                "n2": TargetSpec(
                    ref="n2",
                    role="button",
                    label="Search",
                    display_target="Search",
                    click_effect=Effect.READ,
                    effect=Effect.READ,
                    tags=frozenset({"read_only"}),
                ),
            },
        )

    def dispatch(driver: Any, intent: Intent) -> Result:
        del driver
        return Result(
            action_id=intent.action_id,
            status=result_status,
            code=ErrorCode.OK if result_status == ResultStatus.OK else ErrorCode.UNCERTAIN,
            effect=result_effect,
            evidence_ref=evidence_ref.format(action_id=intent.action_id) if evidence_ref else None,
        )

    driver = _ConcreteTestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        surface_fn=surface_fn,
        read_fn=read_fail,
        dispatch_fn=dispatch,
        effects={StepOp.FILL: Effect.DRAFT, StepOp.CLICK: Effect.READ},
    )
    tracker = BudgetTracker(BudgetCaps(), mono_ns=clock.now_ns)
    guard = BudgetGuard(
        clock=clock,
        tracker=tracker,
        run_id=RUN_ID,
        active_budget_ns=30_000_000_000,
        wall_budget_ns=600_000_000_000,
    )
    journal = _journal(tmp_path, clock)
    executor = Executor(
        task,
        scope,
        driver,
        registry=registry,
        controller=controller,
        authority=authority,
        clock=clock,
        journal=journal,
        driver_owns_journal=False,
        budget=tracker,
        budget_guard=guard,
        run_id=RUN_ID,
        sleep=_no_sleep,
    )
    return executor, driver, journal, clock, reads


@pytest.mark.asyncio
async def test_orders_field_readback_evidence_skips_impossible_final_poll(
    tmp_path: Any,
) -> None:
    executor, driver, journal, clock, reads = _executor_for_orders(
        tmp_path,
        evidence_ref="orders:field:search:{action_id}",
        result_effect=ResultEffect.CONFIRMED,
    )
    observation = _observation(scope=executor.scope, observed_ns=clock.now_ns())
    with journal:
        outcomes = await executor.execute_batch(
            [
                ExecutionTemplate(
                    step=_fill_step("n1"),
                    after_checks=tuple(executor.task.checks),
                )
            ],
            observation,
        )
    assert len(outcomes) == 1
    assert outcomes[0].receipt.state == "VERIFIED"
    assert outcomes[0].reason == "ok_reviewed_orders_field_readback"
    assert outcomes[0].evidence_ref == f"orders:field:search:{outcomes[0].receipt.action_id}"
    assert driver.dispatch_count == 1
    # One fresh pre-write read only; no post-action final-selection poll.
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_orders_rendered_search_evidence_skips_impossible_final_poll(
    tmp_path: Any,
) -> None:
    executor, driver, journal, clock, reads = _executor_for_orders(
        tmp_path,
        evidence_ref="orders:search:{action_id}",
        result_effect=ResultEffect.NONE,
    )
    observation = _observation(scope=executor.scope, observed_ns=clock.now_ns())
    with journal:
        outcomes = await executor.execute_batch(
            [
                ExecutionTemplate(
                    step=_click_step("n2"),
                    after_checks=tuple(executor.task.checks),
                )
            ],
            observation,
        )
    assert len(outcomes) == 1
    assert outcomes[0].receipt.state == "VERIFIED"
    assert outcomes[0].reason == "ok_read_action_with_driver_evidence"
    assert outcomes[0].evidence_ref == f"orders:search:{outcomes[0].receipt.action_id}"
    assert driver.dispatch_count == 1
    assert reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing_or_stale", [None, "orders:field:search:11111111-1111-4111-8111-111111111111"]
)
async def test_orders_fast_path_fails_closed_without_evidence_or_on_commit(
    tmp_path: Any,
    missing_or_stale: str | None,
) -> None:
    executor, _driver, journal, clock, reads = _executor_for_orders(
        tmp_path / "no-evidence",
        evidence_ref=missing_or_stale,
        result_effect=ResultEffect.CONFIRMED,
    )
    executor.verify_wait_ns = 1
    executor.navigation_wait_ns = 1
    executor.sleep = lambda _seconds: asyncio.sleep(0)
    observation = _observation(scope=executor.scope, observed_ns=clock.now_ns())
    with journal:
        outcomes = await executor.execute_batch(
            [
                ExecutionTemplate(
                    step=_fill_step("n1"),
                    after_checks=tuple(executor.task.checks),
                )
            ],
            observation,
        )
    assert outcomes[0].receipt.state != "VERIFIED"
    assert len(reads) >= 2

    # Evidence for a different action class is never fast-pathed.
    executor2, _driver2, journal2, clock2, reads2 = _executor_for_orders(
        tmp_path / "wrong-evidence",
        evidence_ref="orders:field:search:abc:11111111",
        result_effect=ResultEffect.NONE,
    )
    executor2.verify_wait_ns = 1
    executor2.navigation_wait_ns = 1
    executor2.sleep = lambda _seconds: asyncio.sleep(0)
    observation2 = _observation(scope=executor2.scope, observed_ns=clock2.now_ns())
    with journal2:
        outcomes2 = await executor2.execute_batch(
            [
                ExecutionTemplate(
                    step=_click_step("n2"),
                    after_checks=tuple(executor2.task.checks),
                )
            ],
            observation2,
        )
    assert outcomes2[0].receipt.state != "VERIFIED"
    assert len(reads2) >= 1


@pytest.mark.asyncio
async def test_page_signal_waiter_wakes_scopes_coalesces_and_cleans_up() -> None:
    from deskagent.drivers.browser.act import _PageSignalWaiter

    class _FakePage:
        def __init__(self) -> None:
            self.main_frame = object()
            self.other_frame = object()
            self.listeners: dict[str, list[Any]] = {}

        def on(self, name: str, handler: Any) -> None:
            self.listeners.setdefault(name, []).append(handler)

        def remove_listener(self, name: str, handler: Any) -> None:
            if name in self.listeners and handler in self.listeners[name]:
                self.listeners[name].remove(handler)

        def emit(self, name: str, *args: Any) -> None:
            for handler in list(self.listeners.get(name, [])):
                handler(*args)

    page = _FakePage()
    with _PageSignalWaiter(page, origin="http://127.0.0.1:8123", max_wakes=3) as waiter:
        assert waiter.active is True
        # Cross-origin, prefix-collision, subframe requestfinished, and response
        # headers (too early) are all ignored.
        page.emit(
            "response",
            SimpleNamespace(frame=page.main_frame, url="http://127.0.0.1:8123/api/select"),
        )
        page.emit(
            "requestfinished",
            SimpleNamespace(frame=page.main_frame, url="http://127.0.0.1:81230/api"),
        )
        page.emit(
            "requestfinished",
            SimpleNamespace(frame=page.other_frame, url="http://127.0.0.1:8123/api"),
        )
        page.emit("framenavigated", page.other_frame)
        assert await waiter.wait(0.015) is False

        # Same-origin main-frame requestfinished wakes immediately and bursts coalesce.
        t0 = time.monotonic()
        page.emit(
            "requestfinished",
            SimpleNamespace(frame=page.main_frame, url="http://127.0.0.1:8123/api/select"),
        )
        page.emit("load")
        assert await waiter.wait(0.5) is True
        assert time.monotonic() - t0 < 0.2
        assert await waiter.wait(0.01) is False

        # Capped at max_wakes: further bursts fall back to sleep instead of spinning.
        page.emit("domcontentloaded")
        assert await waiter.wait(0.1) is True
        page.emit("domcontentloaded")
        assert await waiter.wait(0.1) is True
        page.emit("domcontentloaded")
        assert await waiter.wait(0.015) is False

    # All listeners removed on exit.
    assert all(not handlers for handlers in page.listeners.values())

    # Listeners are also removed when the body raises.
    with pytest.raises(RuntimeError), _PageSignalWaiter(page, origin="http://127.0.0.1:8123"):
        assert any(page.listeners.values())
        raise RuntimeError("boom")
    assert all(not handlers for handlers in page.listeners.values())

    # Page without listener hooks falls back to polling cleanly.
    with _PageSignalWaiter(object(), origin="http://127.0.0.1:8123") as fallback:
        assert fallback.active is False
        t0 = time.monotonic()
        assert await fallback.wait(0.02) is False
        assert time.monotonic() - t0 >= 0.015
