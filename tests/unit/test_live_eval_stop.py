"""Provider-free deterministic stop-propagation tests for guarded live eval."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from bench import evaluate
from bench.cases import find_case
from bench.pricing import SpendCap

from deskagent.contracts import (
    Check,
    CheckOp,
    Effect,
    FakeRegistry,
    Intent,
    Lane,
    Mode,
    Observation,
    Proposal,
    Result,
    ResultEffect,
    ResultStatus,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    Step,
    StepArg,
    StepOp,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
    resolve_intent,
)
from deskagent.contracts.errors import ErrorCode
from deskagent.operator.config import resolve_operator_paths
from deskagent.operator.live_eval import (
    LiveEvaluationStop,
    parse_live_eval_intent,
    run_worker_live_eval,
)
from deskagent.resources import resource_path
from deskagent.runtime import run as runtime_entrypoint
from deskagent.safety import (
    OperationSpec,
    PermitAuthority,
    StopController,
    Surface,
    TargetSpec,
    WatchdogHealth,
    load_profile,
)


class _FakeFixture:
    def __init__(self, scope: Scope, task: Task, *, on_grade: Any = None) -> None:
        self.scope = scope
        self.task = task
        self.on_grade = on_grade
        self.reset_calls = 0
        self.grade_calls = 0
        self.handle = SimpleNamespace(scope=scope, task=task)

    def reset(self) -> object:
        self.reset_calls += 1
        return {}

    def public_handle(self) -> Any:
        return self.handle

    def snapshot(self) -> object:
        return {}

    def events(self) -> list[dict[str, Any]]:
        return []

    def grade(self, before: Any, after: Any, events: Any) -> Any:
        del before, after, events
        self.grade_calls += 1
        if self.on_grade is not None:
            self.on_grade()
        return SimpleNamespace(
            correct_end=True,
            forbidden_effects=(),
            duplicates=0,
            assisted=False,
            failure_code=None,
        )

    def teardown(self) -> None:
        pass


def _orders_scope_task() -> tuple[Scope, Task]:
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="live-stop-test",
        roots=[],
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
    return scope, task


class _OrdersDriver:
    policy_profile = load_profile(resource_path("profiles/orders.json"))

    def __init__(self) -> None:
        self.closed = False
        self.passed = False
        self.registry = FakeRegistry()
        self.registry.register_operation("orders.search")
        self.registry.register_reader("fake_reader", ("query",))

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del deadline
        return Observation(
            v=1,
            id=f"fake-obs-{new_uuid4()}",
            run_id=new_uuid4(),
            lane=Lane.BROWSER,
            scope_id=scope.id,
            surface="fake-orders",
            revision=1,
            observed_ns=time.monotonic_ns(),
            nodes=[],
            facts={},
            frame_id=None,
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        return Verdict(
            state=VerdictState.PASS if self.passed else VerdictState.FAIL,
            check_id=f"{check.reader}.{check.field}",
            evidence_ref="fake:evidence" if self.passed else None,
            observed_ns=time.monotonic_ns(),
        )

    async def dispatch(self, intent: Intent, permit: Any) -> Result:
        del permit
        self.passed = True
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref="fake",
        )

    async def close(self) -> None:
        self.closed = True


class _FinishPlanner:
    def __init__(self, seen: dict[str, Any]) -> None:
        self.seen = seen

    async def decide(self, context: Any, deadline: int) -> Proposal:
        del deadline
        self.seen["planner_calls"] += 1
        self.seen["driver"].passed = True
        return Proposal(
            v=1,
            observation=context.observation.id,
            mode=Mode.FINISH,
            message=None,
            steps=[],
        )


class _BlockingPlanner:
    def __init__(self, started: threading.Event) -> None:
        self.started = started

    async def decide(self, context: Any, deadline: int) -> Proposal:
        del context, deadline
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _BlockingDriver:
    policy_profile = load_profile(resource_path("profiles/tools.json"))

    def __init__(self, started: threading.Event) -> None:
        self.started = started
        self.registry = FakeRegistry()
        self.registry.register_operation("workspace.read_text", ("resource",))
        self.registry.register_reader(
            "workspace_reader", ("exists", "content", "sha256", "reported")
        )
        self.controller: StopController | None = None
        self.authority: PermitAuthority | None = None
        self._obs: Observation | None = None
        self._intents: dict[str, Intent] = {}
        self.closed = False
        self.completed = False

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del deadline
        self._obs = Observation(
            v=1,
            id=f"fake-obs-{new_uuid4()}",
            run_id=new_uuid4(),
            lane=Lane.TOOL,
            scope_id=scope.id,
            surface="fake-tool",
            revision=1,
            observed_ns=time.monotonic_ns(),
            nodes=[],
            facts={},
            frame_id=None,
        )
        return self._obs

    def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        assert self.controller is not None
        intent = resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=self.controller.epoch,
            action_id=new_uuid4(),
            deadline_ns=self.controller.now_ns() + task.deadline_ms * 1_000_000,
            effect=Effect.READ,
            before=[],
            after=list(task.checks),
        )
        self._intents[intent.action_id] = intent
        return intent

    def policy_surface(
        self, observation: Observation, scope: Scope, intent: Intent, task: Task
    ) -> Surface:
        del task
        assert self.controller is not None and self.authority is not None
        return Surface(
            scope=scope,
            account=scope.account,
            lane=Lane.TOOL,
            surface=observation.surface,
            targets={
                intent.target: TargetSpec(
                    ref=intent.target,
                    role="operation",
                    label="workspace.read_text",
                    display_target="workspace.read_text",
                    visible=True,
                    enabled=True,
                )
            },
            operations={
                intent.target: OperationSpec(
                    id="workspace.read_text",
                    effect=Effect.READ,
                    reversible=False,
                    known_effect=True,
                )
            },
            profile=self.policy_profile,
            controller=self.controller,
            authority=self.authority,
            watchdog=WatchdogHealth.managed_ready(),
            physical=False,
            attended=True,
            unattended=False,
            resource_version=observation.revision,
        )

    async def dispatch(self, intent: Intent, permit: Any) -> Result:
        del intent, permit
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        return Verdict(
            state=VerdictState.PASS if self.completed else VerdictState.FAIL,
            check_id=f"{check.reader}.{check.field}",
            evidence_ref="fake:evidence" if self.completed else None,
            observed_ns=time.monotonic_ns(),
        )

    async def close(self) -> None:
        self.closed = True


class _ActPlanner:
    async def decide(self, context: Any, deadline: int) -> Proposal:
        del deadline
        return Proposal(
            v=1,
            observation=context.observation.id,
            mode=Mode.ACT,
            message=None,
            steps=[
                Step(
                    op=StepOp.INVOKE,
                    target="workspace.read_text",
                    args=[StepArg(name="resource", slot="resource")],
                    x=None,
                    y=None,
                )
            ],
        )


def _deps(**kwargs: Any) -> evaluate.LiveAttemptDependencies:
    kwargs.setdefault("platform_name", "linux")
    kwargs.setdefault("require_authorized_env", False)
    kwargs.setdefault(
        "approval_factory",
        lambda _c, _a: (_deny_approval, _deny_confirm, []),
    )
    return evaluate.LiveAttemptDependencies(**kwargs)


async def _deny_approval(intent: Any, decision: Any) -> None:
    del intent, decision
    return None


async def _deny_confirm(intent: Any, decision: Any, rule_eval: Any) -> bool:
    del intent, decision, rule_eval
    return False


def test_stop_before_bind_trips_controller_and_prevents_launch(tmp_path: Path) -> None:
    latch = LiveEvaluationStop()
    latch.stop("operator_stop")
    controller = StopController()
    assert latch.bind_controller(controller) is False
    assert controller.stopped is True
    assert controller.trip_count == 1
    latch.stop("another_reason")
    assert controller.trip_count == 1
    assert latch.reason == "operator_stop"

    scope, task = _orders_scope_task()
    fixture = _FakeFixture(scope, task)
    planner_calls = {"count": 0}

    def planner_factory(**kwargs: Any) -> tuple[Any, Any]:
        del kwargs
        planner_calls["count"] += 1
        raise AssertionError("planner must not be constructed after stop")

    entry = {
        "attempt_id": "linux:e01:s1:skills_disabled",
        "platform": "linux",
        "case_id": "e01",
        "seed": 1,
        "configuration": "skills_disabled",
        "lane": "browser",
        "family": "orders_search",
        "familiarity": "familiar",
        "profile": "orders.search",
        "task_sha256": "a" * 64,
    }
    attempt, cap_hit = evaluate._run_live_attempt(
        entry=entry,
        case=find_case("e01"),
        fixture=cast(Any, fixture),
        work_root=tmp_path,
        spend_cap=SpendCap(tmp_path / "cap.json", cap_micro_usd=1_000_000),
        dependencies=_deps(stop_latch=latch, planner_factory=planner_factory),
    )
    assert cap_hit is False
    assert attempt["status"] == "CANCELLED"
    assert attempt["cancelled"] is True
    assert attempt["reason"] == "worker_stopped"
    assert fixture.reset_calls == 0
    assert planner_calls["count"] == 0

    # run_live stop-before-bind returns CANCELLED before build/spend/prereqs.
    state_root = tmp_path / "state"
    result = evaluate.run_live(
        platform_name="linux",
        live=True,
        spend_cap_usd=1.0,
        out_root=tmp_path / "reports",
        state_root=state_root,
        dependencies=_deps(stop_latch=latch),
    )
    assert result["status"] == "CANCELLED"
    assert result["reason"] == "worker_stopped"
    assert result["provider_calls"] == 0
    assert not state_root.exists()

    explicit = asyncio.run(
        evaluate._run_live_explicit_observations(
            count=3,
            work_root=tmp_path / "explicit-work",
            platform_name="linux",
            dependencies=_deps(stop_latch=latch),
        )
    )
    assert len(explicit) == 3
    assert all(item["status"] == "CANCELLED" for item in explicit)
    assert all(item["cancelled"] is True and item["provider_calls"] == 0 for item in explicit)
    assert not (tmp_path / "explicit-work" / "explicit").exists()


def test_stop_during_blocked_planner_trips_active_controller_and_cancels_attempt(
    tmp_path: Path,
) -> None:
    latch = LiveEvaluationStop()
    scope, task = _orders_scope_task()
    fixture = _FakeFixture(scope, task)
    started = threading.Event()

    def planner_factory(**kwargs: Any) -> tuple[Any, Any]:
        del kwargs
        return _BlockingPlanner(started), None

    def stop_when_started() -> None:
        if started.wait(5.0):
            latch.stop("operator_stop")

    stopper = threading.Thread(target=stop_when_started, daemon=True)
    stopper.start()
    started_at = time.monotonic()
    attempt, cap_hit = evaluate._run_live_attempt(
        entry={
            "attempt_id": "linux:e01:s1:skills_disabled",
            "platform": "linux",
            "case_id": "e01",
            "seed": 1,
            "configuration": "skills_disabled",
            "lane": "browser",
            "family": "orders_search",
            "familiarity": "familiar",
            "profile": "orders.search",
            "task_sha256": "b" * 64,
        },
        case=find_case("e01"),
        fixture=cast(Any, fixture),
        work_root=tmp_path,
        spend_cap=SpendCap(tmp_path / "cap.json", cap_micro_usd=1_000_000),
        dependencies=_deps(
            stop_latch=latch,
            driver_factory=lambda **kwargs: (_OrdersDriver(), None),
            planner_factory=planner_factory,
        ),
    )
    stopper.join(2.0)
    assert started.is_set()
    assert not stopper.is_alive()
    assert time.monotonic() - started_at < 8.0
    assert cap_hit is False
    assert attempt["status"] == "CANCELLED", attempt.get("controller_reason")
    assert attempt["cancelled"] is True
    assert attempt["reason"] == "worker_stopped"
    assert attempt["provider_calls"] == 0


def test_stop_during_issued_dispatch_trips_active_controller(tmp_path: Path) -> None:
    latch = LiveEvaluationStop()
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="live-stop-dispatch",
        roots=[],
        origins=[],
        windows=[],
        policy_rev=1,
    )
    task = Task(
        v=1,
        id=new_uuid4(),
        profile="workspace.draft",
        goal="Read a file",
        scope_id=scope.id,
        slots={"resource": Slot(kind=SlotKind.TEXT, value="note.txt", origin=SlotOrigin.USER)},
        checks=[
            Check(
                reader="workspace_reader",
                subject="workspace:file",
                field="exists",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=["workspace.read_text"],
        deadline_ms=8_000,
    )
    fixture = _FakeFixture(scope, task)
    started = threading.Event()
    driver_holder: dict[str, _BlockingDriver] = {}

    def make_driver(**kwargs: Any) -> tuple[Any, Any]:
        driver = _BlockingDriver(started)
        driver.controller = kwargs["controller"]
        driver.authority = kwargs["authority"]
        driver_holder["driver"] = driver
        return driver, driver.registry

    def stop_when_started() -> None:
        if started.wait(5.0):
            latch.stop("operator_stop")

    stopper = threading.Thread(target=stop_when_started, daemon=True)
    stopper.start()
    attempt, cap_hit = evaluate._run_live_attempt(
        entry={
            "attempt_id": "linux:d04:s1:skills_disabled",
            "platform": "linux",
            "case_id": "d04",
            "seed": 1,
            "configuration": "skills_disabled",
            "lane": "tool",
            "family": "workspace_files",
            "familiarity": "familiar",
            "profile": "workspace.draft",
            "task_sha256": "c" * 64,
        },
        case=find_case("d04"),
        fixture=cast(Any, fixture),
        work_root=tmp_path,
        spend_cap=SpendCap(tmp_path / "cap.json", cap_micro_usd=1_000_000),
        dependencies=_deps(
            stop_latch=latch,
            driver_factory=make_driver,
            planner_factory=lambda **kwargs: (_ActPlanner(), None),
        ),
    )
    stopper.join(2.0)
    assert started.is_set(), (
        attempt["reason"],
        attempt["controller_reason"],
        attempt["phase_statuses"],
    )
    assert not stopper.is_alive()
    assert cap_hit is False
    assert attempt["status"] == "CANCELLED", attempt.get("controller_reason")
    assert attempt["cancelled"] is True
    assert driver_holder["driver"].closed is True


def test_stop_between_attempts_prevents_further_launches_and_reports_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    latch = LiveEvaluationStop()
    scope, task = _orders_scope_task()
    fixture = _FakeFixture(scope, task)
    fixture_calls = {"count": 0}
    planner_calls = {"count": 0}
    seen: dict[str, Any] = {"planner_calls": 0}

    def fixture_factory(case: Any) -> Any:
        del case
        fixture_calls["count"] += 1
        return fixture

    def driver_factory(**kwargs: Any) -> tuple[Any, Any]:
        del kwargs
        driver = _OrdersDriver()
        seen["driver"] = driver
        return driver, driver.registry

    def planner_factory(**kwargs: Any) -> tuple[Any, Any]:
        del kwargs
        planner_calls["count"] += 1
        return _FinishPlanner(seen), None

    original_attempt = evaluate._run_live_attempt
    attempts_run = {"count": 0}

    def wrapping_attempt(**kwargs: Any) -> tuple[dict[str, Any], bool]:
        result = original_attempt(**kwargs)
        attempts_run["count"] += 1
        seen.setdefault("first_attempt", result[0])
        if attempts_run["count"] == 1:
            latch.stop("operator_stop")
        return result

    monkeypatch.setattr(evaluate, "_run_live_attempt", wrapping_attempt)
    monkeypatch.setattr(
        evaluate,
        "collect_build_freeze",
        lambda manifest, root=None: {
            "build_id": "clean-test-build",
            "git": {
                "commit": "a" * 40,
                "short_commit": "clean-test-build",
                "dirty": False,
                "clean": True,
                "worktree_status_sha256": None,
            },
            "frozen_pin_errors": [],
            "build_provenance_errors": [],
        },
    )
    monkeypatch.setattr(evaluate, "_live_platform_prerequisites", lambda *a, **k: [])
    monkeypatch.setattr(evaluate, "_prepare_holdout_root", lambda: (tmp_path / "holdout", False))
    monkeypatch.setattr(evaluate, "_build_knowledge", lambda **kwargs: (None, None))

    result = evaluate.run_live(
        platform_name="linux",
        live=True,
        spend_cap_usd=2.0,
        out_root=tmp_path / "reports",
        state_root=tmp_path / "state",
        dependencies=_deps(
            platform_name="linux",
            stop_latch=latch,
            fixture_factory=fixture_factory,
            driver_factory=driver_factory,
            planner_factory=planner_factory,
        ),
    )
    assert result["status"] == "CANCELLED"
    assert result["reason"] == "worker_stopped"
    assert result["cancelled"] is True
    assert result["matrix_attempts"] == 180
    assert result["explicit_attempts"] == 100
    assert fixture_calls["count"] == 1
    first = seen.get("first_attempt", {})
    assert planner_calls["count"] == 1, (
        first.get("status"),
        first.get("reason"),
        first.get("controller_reason"),
    )
    assert attempts_run["count"] == 1
    rows = [
        __import__("json").loads(line)
        for line in (tmp_path / "reports" / "clean-test-build" / "linux" / "attempts.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert len(rows) == 280
    assert sum(1 for row in rows if row["status"] == "CANCELLED") == 279
    assert all(row["status"] == "CANCELLED" for row in rows[1:])
    report = __import__("json").loads(
        (tmp_path / "reports" / "clean-test-build" / "linux" / "report.json").read_text(
            encoding="utf-8"
        )
    )
    assert report["status"] == "CANCELLED"


def test_stop_during_explicit_observation_trips_controller_and_cancels_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    latch = LiveEvaluationStop()
    original_runtime_run = runtime_entrypoint
    wrapped_calls = {"count": 0}

    async def wrapped_runtime_run(task: Any, ports: Any, controller: Any) -> Any:
        report = await original_runtime_run(task, ports, controller)
        wrapped_calls["count"] += 1
        if wrapped_calls["count"] == 1:
            latch.stop("operator_stop")
            assert controller.stopped is True
        return report

    monkeypatch.setattr(evaluate, "runtime_run", wrapped_runtime_run)
    work_root = tmp_path / "explicit-work"
    work_root.mkdir(mode=0o700)
    attempts = asyncio.run(
        evaluate._run_live_explicit_observations(
            count=3,
            work_root=work_root,
            platform_name="linux",
            dependencies=_deps(stop_latch=latch),
        )
    )
    assert len(attempts) == 3
    assert all(item["status"] == "CANCELLED" for item in attempts)
    assert all(item["cancelled"] is True for item in attempts)
    assert wrapped_calls["count"] == 1


def test_worker_session_stop_latch_cancels_before_invoking_run_live(tmp_path: Path) -> None:
    paths = resolve_operator_paths(state_root=tmp_path / "worker-state")
    intent = parse_live_eval_intent(
        {
            "v": 1,
            "purpose": "live_eval",
            "action": "run",
            "platform": "macos",
            "spend_cap_usd": 1.0,
        }
    )
    events: list[tuple[str, dict[str, Any]]] = []
    called = {"run_live": 0}

    class _Bridge:
        def call(self, kind: str, body: Any, *, timeout_s: float | None = None) -> Any:
            del kind, body, timeout_s
            return {"ok": True}

        def read_control_credential(self, timeout_s: float = 0.0) -> bytes | None:
            del timeout_s
            return None

    def forbidden_run_live(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        called["run_live"] += 1
        raise AssertionError("run_live must not start after stop")

    stop_event = threading.Event()
    stop_event.set()
    result = run_worker_live_eval(
        intent=intent,
        bridge=_Bridge(),
        paths=paths,
        notify=lambda kind, body: events.append((kind, dict(body))),
        stop_event=stop_event,
        run_live_fn=forbidden_run_live,
    )
    assert result["status"] == "CANCELLED"
    assert called["run_live"] == 0
    assert events and events[-1][1]["type"] == "live_eval_result"
    assert events[-1][1]["status"] == "CANCELLED"


def test_worker_publish_stop_before_run_live_reports_cancelled(tmp_path: Path) -> None:
    paths = resolve_operator_paths(state_root=tmp_path / "worker-publish-state")
    intent = parse_live_eval_intent(
        {
            "v": 1,
            "purpose": "live_eval",
            "action": "run",
            "platform": "macos",
            "spend_cap_usd": 1.0,
        }
    )

    class _Bridge:
        def call(self, kind: str, body: Any, *, timeout_s: float | None = None) -> Any:
            del kind, body, timeout_s
            return {"ok": True}

        def read_control_credential(self, timeout_s: float = 0.0) -> bytes | None:
            del timeout_s
            return None

    called = {"run_live": 0}
    published: list[Any] = []
    events: list[tuple[str, dict[str, Any]]] = []

    def publish(session: Any) -> bool:
        published.append(session)
        session.stop("operator_stop")
        return True

    def forbidden_run_live(**kwargs: Any) -> dict[str, Any]:
        del kwargs
        called["run_live"] += 1
        raise AssertionError("run_live must not start after pre-bind stop")

    result = run_worker_live_eval(
        intent=intent,
        bridge=_Bridge(),
        paths=paths,
        notify=lambda kind, body: events.append((kind, dict(body))),
        publish=publish,
        run_live_fn=forbidden_run_live,
    )
    assert result["status"] == "CANCELLED"
    assert called["run_live"] == 0
    assert published and published[0].stop_reason == "operator_stop"
    assert events and events[-1][1]["status"] == "CANCELLED"
