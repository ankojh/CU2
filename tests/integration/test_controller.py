"""Ticket 11 acceptance tests: serialized execution, verification and recovery.

All tests are offline and deterministic unless explicitly marked ``browser`` /
``allow_loopback`` for the real disposable Chromium orders fixture.  Fake
faults use a deterministic clock, an instant sleep, scripted drivers/planners
and isolated temporary journals/locks.  Provider integration uses the real
official Anthropic SDK with ``httpx2.MockTransport`` and fake SSE streams (no
network, credential or paid call).
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import datetime
import inspect
import json
import os
import stat
import subprocess
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from bench.cases import find_case
from bench.fixtures import start

from deskagent.contracts import (
    Check,
    CheckOp,
    Effect,
    ErrorCode,
    FakeClock,
    FakePlanner,
    FakeRegistry,
    Intent,
    Lane,
    Mode,
    Node,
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
    StopRequested,
    Task,
    UnavailableError,
    Verdict,
    VerdictState,
    default_effect_for_op,
    new_uuid4,
    resolve_intent,
)
from deskagent.drivers.browser import BrowserDriver
from deskagent.drivers.tools import Toolkit, WorkspaceDescriptor, load_tools_profile
from deskagent.knowledge import (
    ExplicitSkillCommand,
    Grant,
    KnowledgeRegistry,
    Rule,
    SkillRuntimeContext,
    local_operator,
    parse_map,
    parse_skill,
)
from deskagent.planner import AnthropicPlanner, PlannerContext
from deskagent.planner import anthropic_client as anthropic_client_module
from deskagent.planner import prompt as prompt_module
from deskagent.runtime import (
    BoundedEventBus,
    RuntimePorts,
    TerminalStatus,
    acquire_session_lock,
    recover,
    recover_with_report,
    run,
)
from deskagent.runtime import lease as lease_module
from deskagent.runtime.executor import (
    BudgetGuard,
    ExecutionTemplate,
    Executor,
)
from deskagent.runtime.lease import SessionLeaseError, SessionLockError
from deskagent.runtime.recover import parse_reconcile_proof
from deskagent.runtime.verify import (
    expected_check_id,
    is_image_only_check,
    validate_check,
    verify_checks,
)
from deskagent.safety import (
    Approval,
    OperationSpec,
    Permit,
    PermitAuthority,
    PermitError,
    StopController,
    StopReason,
    Surface,
    TargetSpec,
    TrustedLocalDisplay,
    WatchdogHealth,
    begin_approval,
    load_profile,
)
from deskagent.state import (
    ActionState,
    BudgetCaps,
    BudgetTracker,
    FakeKeychain,
    Journal,
    StorageError,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
RUN_ID = "33333333-3333-4333-9333-333333333333"
API_KEY = "test-key-not-real"
CLOCK_START = 5_000_000_000
APPROVAL_EXPIRY_NS = 30_000_000_000
HARD_WALL_NS = 600_000_000_000


# ---------------------------------------------------------------------------
# Small deterministic builders
# ---------------------------------------------------------------------------


def _slot(
    value: str | int | bool, *, kind: SlotKind = SlotKind.TEXT, origin: SlotOrigin = SlotOrigin.USER
) -> Slot:
    return Slot(kind=kind, value=value, origin=origin)


def _scope(
    *,
    origins: Sequence[str] = ("https://example.com",),
    roots: Sequence[str] = (),
    account: str = "tenant-test",
) -> Scope:
    return Scope(
        v=1,
        id=new_uuid4(),
        account=account,
        roots=list(roots),
        origins=list(origins),
        windows=[],
        policy_rev=1,
    )


def _check(
    *,
    reader: str = "reader1",
    field: str = "value",
    op: CheckOp = CheckOp.EXISTS,
    expected_slot: str | None = None,
    subject: str = "subject:1",
) -> Check:
    return Check(
        reader=reader,
        subject=subject,
        field=field,
        op=op,
        expected_slot=expected_slot,
    )


def _task(
    scope: Scope,
    *,
    profile: str = "base",
    slots: Mapping[str, Slot] | None = None,
    checks: Sequence[Check] | None = None,
    allow: Sequence[str] = ("inspect", "fill", "click", "invoke", "run_skill"),
    deadline_ms: int = 30_000,
) -> Task:
    return Task(
        v=1,
        id=new_uuid4(),
        profile=profile,
        goal="Ticket 11 controller test",
        scope_id=scope.id,
        slots=dict(slots) if slots is not None else {"value": _slot("hello")},
        checks=list(checks) if checks is not None else [_check()],
        allow=list(allow),
        deadline_ms=deadline_ms,
    )


def _registry(*, reader: str = "reader1", fields: Sequence[str] = ("value",)) -> FakeRegistry:
    reg = FakeRegistry()
    reg.register_reader(reader, fields=fields)
    return reg


def _journal(tmp_path: Path, clock: FakeClock | None = None, *, name: str = "journal") -> Journal:
    return Journal(
        data_dir=tmp_path / name,
        keychain=FakeKeychain(),
        allowed_roots=(),
        privacy_hardening=False,
        mono_ns=clock.now_ns if clock is not None else None,
    )


def _lock_path(tmp_path: Path, name: str = "session.lock") -> Path:
    return tmp_path / name


def _fill_step(target: str = "n1", slot: str = "value") -> Step:
    return Step(
        op=StepOp.FILL,
        target=target,
        args=[StepArg(name="value", slot=slot)],
        x=None,
        y=None,
    )


def _click_step(target: str = "n2") -> Step:
    return Step(op=StepOp.CLICK, target=target, args=[], x=None, y=None)


def _inspect_step(target: str = "n1") -> Step:
    return Step(op=StepOp.INSPECT, target=target, args=[], x=None, y=None)


def _default_nodes() -> tuple[Node, ...]:
    return (
        Node(
            ref="n1",
            role="textbox",
            label="Field",
            enabled=True,
            visible=True,
            bounds=None,
            actions=["fill", "click", "inspect"],
        ),
        Node(
            ref="n2",
            role="button",
            label="Button",
            enabled=True,
            visible=True,
            bounds=None,
            actions=["click", "inspect"],
        ),
    )


def _observation(
    scope: Scope,
    *,
    obs_id: str = "obs1",
    run_id: str = RUN_ID,
    lane: Lane = Lane.BROWSER,
    surface: str = "page",
    revision: int = 1,
    observed_ns: int,
    nodes: Sequence[Node] | None = None,
    facts: Mapping[str, Any] | None = None,
) -> Observation:
    return Observation(
        v=1,
        id=obs_id,
        run_id=run_id,
        lane=lane,
        scope_id=scope.id,
        surface=surface,
        revision=revision,
        observed_ns=observed_ns,
        nodes=list(nodes) if nodes is not None else list(_default_nodes()),
        facts=dict(facts) if facts is not None else {"title": "Demo"},
        frame_id=None,
    )


def _no_sleep(_seconds: float) -> Awaitable[None]:
    async def _done() -> None:
        return None

    return _done()


def _read_fail_first_pass(clock: FakeClock) -> Callable[[_TestDriver, Check, int], Verdict]:
    def _read(driver: _TestDriver, check: Check, call_index: int) -> Verdict:
        del driver
        now = clock.now_ns()
        check_id = expected_check_id(check)
        if call_index == 1:
            return Verdict(
                state=VerdictState.FAIL,
                check_id=check_id,
                evidence_ref="ev:fail",
                observed_ns=now,
            )
        return Verdict(
            state=VerdictState.PASS,
            check_id=check_id,
            evidence_ref="ev:pass",
            observed_ns=now,
        )

    return _read


def _read_always_fail(clock: FakeClock) -> Callable[[_TestDriver, Check, int], Verdict]:
    def _read(driver: _TestDriver, check: Check, call_index: int) -> Verdict:
        del driver, call_index
        return Verdict(
            state=VerdictState.FAIL,
            check_id=expected_check_id(check),
            evidence_ref="ev:fail",
            observed_ns=clock.now_ns(),
        )

    return _read


def _read_always_pass(clock: FakeClock) -> Callable[[_TestDriver, Check, int], Verdict]:
    def _read(driver: _TestDriver, check: Check, call_index: int) -> Verdict:
        del driver, call_index
        return Verdict(
            state=VerdictState.PASS,
            check_id=expected_check_id(check),
            evidence_ref="ev:pass",
            observed_ns=clock.now_ns(),
        )

    return _read


# ---------------------------------------------------------------------------
# Scripted planners, surfaces and test drivers
# ---------------------------------------------------------------------------


PlannerAction = Callable[[PlannerContext], Proposal]


def _act_proposal(context: PlannerContext, steps: Sequence[Step]) -> Proposal:
    return Proposal(
        v=1,
        observation=context.observation.id,
        mode=Mode.ACT,
        message=None,
        steps=list(steps),
    )


def _finish_proposal(context: PlannerContext) -> Proposal:
    return Proposal(
        v=1,
        observation=context.observation.id,
        mode=Mode.FINISH,
        message=None,
        steps=[],
    )


def _observe_proposal(context: PlannerContext, target: str = "n1") -> Proposal:
    return Proposal(
        v=1,
        observation=context.observation.id,
        mode=Mode.OBSERVE,
        message=None,
        steps=[_inspect_step(target)],
    )


def _clarify_proposal(context: PlannerContext, message: str = "Need operator input") -> Proposal:
    return Proposal(
        v=1,
        observation=context.observation.id,
        mode=Mode.CLARIFY,
        message=message,
        steps=[],
    )


def _skill_proposal(context: PlannerContext, target: str, args: Sequence[StepArg] = ()) -> Proposal:
    return Proposal(
        v=1,
        observation=context.observation.id,
        mode=Mode.SKILL,
        message=None,
        steps=[
            Step(
                op=StepOp.RUN_SKILL,
                target=target,
                args=list(args),
                x=None,
                y=None,
            )
        ],
    )


class _ScriptedPlanner:
    """Async scripted planner with optional gate for stop/cancel timing tests."""

    def __init__(
        self,
        actions: Sequence[PlannerAction | Proposal] = (),
        *,
        default: PlannerAction | Proposal | None = None,
        gate: asyncio.Event | None = None,
        started: asyncio.Event | None = None,
        ignore_cancel: bool = False,
    ) -> None:
        self._pending: deque[PlannerAction | Proposal] = deque(actions)
        self._default = default
        self.gate = gate
        self.started = started
        self.ignore_cancel = ignore_cancel
        self.contexts: list[PlannerContext] = []
        self.deadlines: list[int] = []
        self.calls = 0
        self.cancelled = 0

    async def decide(self, context: PlannerContext, deadline: int) -> Proposal:
        self.calls += 1
        self.contexts.append(context)
        self.deadlines.append(deadline)
        if self.started is not None:
            self.started.set()
        if self.gate is not None:
            if self.ignore_cancel:
                while not self.gate.is_set():
                    try:
                        await self.gate.wait()
                    except asyncio.CancelledError:
                        self.cancelled += 1
            else:
                try:
                    await self.gate.wait()
                except asyncio.CancelledError:
                    self.cancelled += 1
                    raise
        action = self._pending.popleft() if self._pending else self._default
        if action is None:
            raise UnavailableError("no scripted proposal is available")
        if callable(action):
            return action(context)
        return action


def _fill_action(target: str = "n1", slot: str = "value") -> PlannerAction:
    step = _fill_step(target=target, slot=slot)
    return lambda context: _act_proposal(context, [step])


def _click_action(target: str = "n2") -> PlannerAction:
    step = _click_step(target=target)
    return lambda context: _act_proposal(context, [step])


def _default_surface_targets(observation: Observation) -> dict[str, TargetSpec]:
    return {
        node.ref: TargetSpec(
            ref=node.ref,
            role=node.role,
            label=node.label,
            display_target=node.label or None,
            visible=node.visible,
            enabled=node.enabled,
        )
        for node in observation.nodes
    }


def _make_surface(
    *,
    scope: Scope,
    observation: Observation,
    intent: Intent,
    task: Task,
    controller: StopController,
    authority: PermitAuthority,
    profile: Any = None,
    targets: Mapping[str, TargetSpec] | None = None,
    operation: OperationSpec | None = None,
    operations: Mapping[str, OperationSpec] | None = None,
    watchdog: WatchdogHealth | None = None,
    physical: bool = False,
    slot_bindings: Mapping[str, str] | None = None,
) -> Surface:
    del task
    chosen_profile = profile if profile is not None else load_profile()
    chosen_targets = dict(targets) if targets is not None else _default_surface_targets(observation)
    if operations is None:
        if operation is not None:
            chosen_operations = {intent.target: operation}
        else:
            effect = intent.effect if intent.effect != Effect.DENY else Effect.READ
            reversible = effect == Effect.DRAFT and intent.op in (
                StepOp.FILL,
                StepOp.CLICK,
                StepOp.SCROLL,
                StepOp.POINT,
            )
            chosen_operations = {
                intent.target: OperationSpec(
                    id=f"{observation.lane.value}.{intent.op.value}",
                    effect=effect,
                    reversible=reversible,
                    known_effect=True,
                )
            }
    else:
        chosen_operations = dict(operations)
    origin: str | None = None
    domain: str | None = None
    if observation.lane == Lane.BROWSER and scope.origins:
        origin = scope.origins[0]
        parsed = origin.split("://", 1)
        if len(parsed) == 2:
            domain = parsed[1].split("/", 1)[0].split(":", 1)[0]
    health = (
        watchdog
        if watchdog is not None
        else (
            WatchdogHealth.physical_ready(mode="native")
            if observation.lane == Lane.DESKTOP
            else WatchdogHealth.managed_ready()
        )
    )
    return Surface(
        scope=scope,
        account=scope.account,
        lane=observation.lane,
        surface=observation.surface,
        origin=origin,
        domain=domain,
        targets=chosen_targets,
        operation=chosen_operations.get(intent.target),
        operations=chosen_operations,
        profile=chosen_profile,
        controller=controller,
        authority=authority,
        watchdog=health,
        physical=physical or observation.lane == Lane.DESKTOP,
        attended=True,
        unattended=False,
        slot_bindings=dict(slot_bindings or {}),
        resource_version=observation.revision,
    )


def _make_intent(
    driver: _TestDriver,
    step: Step,
    observation: Observation,
    task: Task,
) -> Intent:
    epoch = driver.controller.epoch if driver.controller is not None else 0
    effect = driver.effects.get(step.op, default_effect_for_op(step.op))
    return resolve_intent(
        step,
        observation,
        task,
        registry=driver.registry,
        epoch=epoch,
        action_id=new_uuid4(),
        deadline_ns=driver.clock.now_ns() + task.deadline_ms * 1_000_000,
        effect=effect,
        before=driver.before,
        after=driver.after,
        frame=driver.frame,
    )


# Shared CI machines can hold a test up. The blocked calls below sleep for 10 seconds,
# so a broken limit still shows with this extra time.
CI_DELAY_S = 0.4 if os.environ.get("CI") else 0.0

ObserveHook = Callable[["_TestDriver"], Any]
DispatchHook = Callable[["_TestDriver", Intent], Any]
ReadHook = Callable[["_TestDriver", Check, int], Any]


class _TestDriver:
    """Configurable in-memory fake driver with ordered call recording."""

    def __init__(
        self,
        scope: Scope,
        clock: FakeClock,
        *,
        controller: StopController | None = None,
        authority: PermitAuthority | None = None,
        registry: FakeRegistry | None = None,
        lane: Lane = Lane.BROWSER,
        surface: str = "page",
        run_id: str = RUN_ID,
        obs_id_prefix: str = "obs",
        nodes: Sequence[Node] | None = None,
        facts: Mapping[str, Any] | None = None,
        observed_offset_ns: int = 0,
        effects: Mapping[StepOp, Effect] | None = None,
        before: Sequence[Check] = (),
        after: Sequence[Check] = (),
        frame: Any = None,
        observe_fn: ObserveHook | None = None,
        dispatch_fn: DispatchHook | None = None,
        read_fn: ReadHook | None = None,
        default_read_fail_count: int = 1,
        policy_profile: Any = None,
        sync_resolve: bool = False,
    ) -> None:
        self.scope = scope
        self.clock = clock
        self.controller = controller
        self.authority = authority
        self.registry = registry if registry is not None else _registry()
        self.lane = lane
        self.surface = surface
        self.run_id = run_id
        self.obs_id_prefix = obs_id_prefix
        self.nodes = tuple(nodes) if nodes is not None else _default_nodes()
        self.facts = dict(facts) if facts is not None else {"title": "Demo"}
        self.observed_offset_ns = observed_offset_ns
        self.effects = dict(effects or {})
        self.before = tuple(before)
        self.after = tuple(after)
        self.frame = frame
        self.observe_fn = observe_fn
        self.dispatch_fn = dispatch_fn
        self.read_fn = read_fn
        self.default_read_fail_count = default_read_fail_count
        self.policy_profile = policy_profile
        self.calls: list[str] = []
        self.observe_count = 0
        self.resolve_count = 0
        self.dispatch_count = 0
        self.read_count = 0
        self.close_count = 0
        self.observations: list[Observation] = []
        self.intents: list[Intent] = []
        self.permits: list[object] = []
        self.permits_consumed_at_dispatch: list[bool] = []
        self.reads: list[Check] = []
        self.last_observation: Observation | None = None
        self.closed = False
        self._sync_resolve = sync_resolve

    def _record(self, name: str) -> None:
        self.calls.append(name)

    def _build_observation(self) -> Observation:
        now = self.clock.now_ns()
        observation = _observation(
            self.scope,
            obs_id=f"{self.obs_id_prefix}{self.observe_count}",
            run_id=self.run_id,
            lane=self.lane,
            surface=self.surface,
            revision=self.observe_count,
            observed_ns=max(0, now - self.observed_offset_ns),
            nodes=self.nodes,
            facts=self.facts,
        )
        self.last_observation = observation
        return observation

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del deadline
        self._record("observe")
        if scope.id != self.scope.id:
            raise AssertionError("fake driver observed a different scope")
        self.observe_count += 1
        if self.observe_fn is not None:
            raw = self.observe_fn(self)
            if inspect.isawaitable(raw):
                raw = await raw
            if isinstance(raw, Observation):
                self.last_observation = raw
                observation = raw
            else:
                observation = self._build_observation()
        else:
            observation = self._build_observation()
        self.observations.append(observation)
        return observation

    def _resolve_now(self, step: Step, observation: Observation, task: Task) -> Intent:
        self.resolve_count += 1
        intent = _make_intent(self, step, observation, task)
        self.intents.append(intent)
        return intent

    async def resolve(self, step: Step, observation: Observation, task: Task) -> Intent:
        self._record("resolve")
        return self._resolve_now(step, observation, task)

    async def dispatch(self, intent: Intent, permit: object) -> Result:
        self._record("dispatch")
        self.dispatch_count += 1
        self.intents.append(intent)
        self.permits.append(permit)
        self.permits_consumed_at_dispatch.append(bool(getattr(permit, "consumed", False)))
        if self.dispatch_fn is not None:
            raw = self.dispatch_fn(self, intent)
            if inspect.isawaitable(raw):
                raw = await raw
            return cast(Result, raw)
        effect = ResultEffect.NONE if intent.effect == Effect.READ else ResultEffect.CONFIRMED
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=effect,
            evidence_ref=None,
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        self._record("read")
        self.read_count += 1
        self.reads.append(check)
        if self.read_fn is not None:
            raw = self.read_fn(self, check, self.read_count)
            if inspect.isawaitable(raw):
                raw = await raw
            return cast(Verdict, raw)
        now = self.clock.now_ns()
        check_id = expected_check_id(check)
        if self.read_count <= self.default_read_fail_count:
            return Verdict(
                state=VerdictState.FAIL,
                check_id=check_id,
                evidence_ref="ev:fail",
                observed_ns=now,
            )
        return Verdict(
            state=VerdictState.PASS,
            check_id=check_id,
            evidence_ref="ev:pass",
            observed_ns=now,
        )

    async def close(self) -> None:
        self._record("close")
        self.close_count += 1
        self.closed = True


class _ConcreteTestDriver(_TestDriver):
    """Fake driver that owns policy_surface and consumes its own permit once."""

    def __init__(
        self,
        scope: Scope,
        clock: FakeClock,
        *,
        controller: StopController,
        authority: PermitAuthority,
        surface_fn: Callable[[_TestDriver, Observation, Scope, Intent, Task], Surface],
        **kwargs: Any,
    ) -> None:
        super().__init__(
            scope,
            clock,
            controller=controller,
            authority=authority,
            **kwargs,
        )
        self.surface_fn = surface_fn
        self.policy_surface_calls = 0

    def policy_surface(
        self,
        observation: Observation,
        scope: Scope,
        intent: Intent,
        task: Task,
    ) -> Surface:
        self.policy_surface_calls += 1
        return self.surface_fn(self, observation, scope, intent, task)

    async def dispatch(self, intent: Intent, permit: object) -> Result:
        from deskagent.safety import DispatchGate

        self._record("dispatch")
        self.dispatch_count += 1
        self.intents.append(intent)
        self.permits.append(permit)

        async def runner_start() -> Result:
            self.permits_consumed_at_dispatch.append(bool(getattr(permit, "consumed", False)))
            if self.dispatch_fn is not None:
                raw = self.dispatch_fn(self, intent)
                if inspect.isawaitable(raw):
                    raw = await raw
                return cast(Result, raw)
            effect = ResultEffect.NONE if intent.effect == Effect.READ else ResultEffect.CONFIRMED
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.OK,
                code=ErrorCode.OK,
                effect=effect,
                evidence_ref=None,
            )

        gate = DispatchGate(
            cast(StopController, self.controller),
            cast(PermitAuthority, self.authority),
        )
        return cast(Result, await gate.handoff_async(intent, permit, runner_start))


class _MacStyleDriver(_ConcreteTestDriver):
    """Injected macOS-style driver with sync resolve, native physical surface."""

    def resolve(  # type: ignore[override]
        self, step: Step, observation: Observation, task: Task
    ) -> Intent:
        self._record("resolve")
        return self._resolve_now(step, observation, task)


# ---------------------------------------------------------------------------
# Approval / permit helpers
# ---------------------------------------------------------------------------


def _approval_provider(
    authority: PermitAuthority,
    *,
    clock: FakeClock | None = None,
    advance_ns: int = 0,
    edit_task: Task | None = None,
    after_confirm: Callable[[], None] | None = None,
) -> Callable[[Intent, Any], Approval | None]:
    def _approve(intent: Intent, decision: Any) -> Approval | None:
        prompt = begin_approval(intent, decision=decision, authority=authority)
        approval = TrustedLocalDisplay(authority).confirm(prompt, approved=True)
        if after_confirm is not None:
            after_confirm()
        if edit_task is not None and "value" in edit_task.slots:
            edit_task.slots["value"] = _slot("operator-edited")
        if clock is not None and advance_ns:
            clock.advance(advance_ns)
        return approval

    return _approve


def _lease_flags(lease: Any) -> tuple[bool, bool]:
    return (bool(lease.held), bool(lease.claimed))


def _journal_states(journal: Journal, run_id: str | None = None) -> list[str]:
    return [receipt.state.value for receipt in journal.list_receipts(run_id)]


def _unresolved(journal: Journal, scope: Scope) -> list[Any]:
    return list(journal.unresolved(scope))


def _assert_lease_reacquirable(lock_path: Path) -> None:
    lease = acquire_session_lock(lock_path, owner="test-reacquire")
    try:
        assert lease.held
    finally:
        lease.release()


# ---------------------------------------------------------------------------
# Basic controller, no-op, prechecks and report safety
# ---------------------------------------------------------------------------


async def test_noop_task_verifies_with_zero_dispatches_and_zero_provider_calls(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    task = _task(scope)
    registry = _registry()
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_always_pass(clock),
    )
    planner = _ScriptedPlanner()
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
    assert report.status == TerminalStatus.VERIFIED
    assert report.reason == "verified_noop"
    assert report.noop is True
    assert report.dispatches == 0
    assert report.planner_calls == 0
    assert planner.calls == 0
    assert driver.dispatch_count == 0
    assert driver.observe_count == 1
    assert driver.read_count == 1
    assert report.provider_requests == 0
    assert report.evidence_refs == ("ev:pass",)
    assert report.timings_ns
    assert report.guard_trace[0] == "stop"
    assert "observe" in report.guard_trace
    dumped = report.to_dict()
    json.dumps(dumped)
    assert dumped["status"] == "VERIFIED"
    assert dumped["noop"] is True
    _assert_lease_reacquirable(_lock_path(tmp_path))


async def test_config_errors_and_invalid_task_fail_closed_before_observation(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(scope, clock, controller=controller, authority=authority)

    invalid: Any = {"not": "a task"}
    bad_report = await run(
        invalid,
        RuntimePorts(
            scope=scope,
            driver=driver,
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=_lock_path(tmp_path, "invalid.lock"),
        ),
        controller,
    )
    assert bad_report.status == TerminalStatus.FAILED
    assert driver.observe_count == 0
    assert driver.dispatch_count == 0

    other_scope = _scope()
    mismatch = _task(other_scope)
    mismatch_report = await run(
        mismatch,
        RuntimePorts(
            scope=scope,
            driver=driver,
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=_lock_path(tmp_path, "mismatch.lock"),
        ),
        controller,
    )
    assert mismatch_report.status == TerminalStatus.FAILED
    assert driver.observe_count == 0
    assert task.scope_id == scope.id


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("reader", "check_reader_not_registered"),
        ("field", "check_field_not_registered"),
        ("image", "image_hash_is_not_evidence"),
        ("missing_slot", "check_expected_slot_missing"),
        ("profile_check", "unknown_profile"),
        ("profile_mismatch", "unknown_profile"),
        ("capabilities", "capabilities_unavailable"),
    ],
)
async def test_prechecks_block_before_observation_or_dispatch(
    tmp_path: Path,
    case: str,
    expected_reason: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    profile = "base"
    checks: list[Check] = []
    slots: dict[str, Slot] = {"value": _slot("hello")}
    if case == "reader":
        checks = [_check(reader="unregistered_reader", field="value")]
    elif case == "field":
        checks = [_check(reader="reader1", field="unregistered_field")]
    elif case == "image":
        checks = [_check(reader="reader1", field="image_hash")]
    elif case == "missing_slot":
        checks = [_check(op=CheckOp.EQ, expected_slot="missing_slot")]
    elif case == "profile_mismatch":
        profile = "missing_profile"
    task = _task(scope, profile=profile, slots=slots, checks=checks or [_check()])
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_always_pass(clock),
    )
    planner = _ScriptedPlanner()
    ports_kwargs: dict[str, Any] = {}
    if case == "profile_check":
        ports_kwargs["profile_check"] = lambda _task: False
    if case == "capabilities":
        ports_kwargs["capabilities_check"] = lambda _task, _scope, _driver: False
    report = await run(
        task,
        RuntimePorts(
            scope=scope,
            driver=driver,
            registry=registry,
            planner=planner,
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=_lock_path(tmp_path),
            **ports_kwargs,
        ),
        controller,
    )
    assert report.status == TerminalStatus.BLOCKED
    assert report.reason == expected_reason
    assert driver.observe_count == 0
    assert driver.dispatch_count == 0
    assert planner.calls == 0


# ---------------------------------------------------------------------------
# 100 stop iterations at every checkpoint / transition
# ---------------------------------------------------------------------------


_PLANNER_CHECKPOINTS = (
    "observe",
    "planner",
    "validate_step",
    "prepare",
    "resolved",
    "classified",
    "approval_requested",
    "approval_returned",
    "recheck",
    "fresh_read",
    "prepared",
    "issuing",
    "permit_authorized",
    "dispatch_start",
    "dispatch_returned",
    "ack",
    "verify_start",
    "verify_poll",
)
_POST_DISPATCH_CHECKPOINTS = frozenset({"dispatch_returned", "ack", "verify_start", "verify_poll"})


async def _collect_baseline_checkpoints(tmp_path: Path) -> list[str]:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner(
        [_fill_action(), _finish_proposal],
    )
    journal = _journal(tmp_path, clock, name="baseline")
    seen: list[str] = []

    def checkpoint(name: str) -> None:
        seen.append(name)

    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                approval_provider=_approval_provider(authority),
                lease_path=_lock_path(tmp_path, "baseline.lock"),
                sleep=_no_sleep,
                checkpoint=checkpoint,
            ),
            controller,
        )
    assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
    return seen


@pytest.mark.asyncio
async def test_baseline_checkpoint_set_matches_expected_transitions(tmp_path: Path) -> None:
    seen = await _collect_baseline_checkpoints(tmp_path)
    indices = {name: seen.index(name) for name in _PLANNER_CHECKPOINTS}
    assert seen.count("planner") >= 2
    assert indices["planner"] < indices["validate_step"]
    ordered = (
        "validate_step",
        "prepare",
        "resolved",
        "classified",
        "approval_requested",
        "approval_returned",
        "recheck",
        "fresh_read",
        "prepared",
        "issuing",
        "permit_authorized",
        "dispatch_start",
        "dispatch_returned",
        "ack",
        "verify_start",
    )
    positions = [indices[name] for name in ordered]
    assert positions == sorted(positions)
    assert max(seen.index(name) for name in ordered) < max(
        index for index, name in enumerate(seen) if name == "verify_poll"
    )
    assert seen.index("observe") < indices["planner"]


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint_name", _PLANNER_CHECKPOINTS)
async def test_stop_at_every_checkpoint_100_iterations_releases_and_recovers(
    tmp_path: Path,
    checkpoint_name: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    journal = _journal(tmp_path, clock, name=f"journal-{checkpoint_name}")
    lock_path = _lock_path(tmp_path, f"lock-{checkpoint_name}")
    with journal:
        for iteration in range(100):
            run_id = new_uuid4()
            task = _task(scope)
            controller = StopController(clock=clock)
            authority = PermitAuthority(controller, clock=clock)
            driver = _TestDriver(
                scope,
                clock,
                controller=controller,
                authority=authority,
                registry=registry,
                run_id=run_id,
                effects={StepOp.FILL: Effect.COMMIT},
                read_fn=_read_fail_first_pass(clock),
            )
            planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
            state: dict[str, Any] = {"dispatch_at_fence": None, "fired": False}

            def checkpoint(
                name: str,
                *,
                target: str = checkpoint_name,
                current_driver: _TestDriver = driver,
                current_controller: StopController = controller,
                tracker: dict[str, Any] = state,
            ) -> None:
                if target == "verify_poll" and current_driver.dispatch_count == 0:
                    return
                if name == target and not tracker["fired"]:
                    tracker["fired"] = True
                    tracker["dispatch_at_fence"] = current_driver.dispatch_count
                    current_controller.trip(StopReason.OPERATOR)

            report = await run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=registry,
                    journal=journal,
                    planner=planner,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    approval_provider=_approval_provider(authority),
                    lease_path=lock_path,
                    sleep=_no_sleep,
                    checkpoint=checkpoint,
                    run_id=run_id,
                ),
                controller,
            )
            assert state["fired"], f"checkpoint {checkpoint_name} was never reached"
            assert report.status == TerminalStatus.CANCELLED, (
                checkpoint_name,
                iteration,
                report.reason,
                report.receipts,
            )
            assert report.run_id == run_id
            assert driver.dispatch_count == state["dispatch_at_fence"]
            assert driver.dispatch_count <= 1
            states = _journal_states(journal, run_id)
            assert "PREPARED" not in states
            assert "ISSUING" not in states
            unresolved = _unresolved(journal, scope)
            assert len(unresolved) <= 1
            if checkpoint_name in _POST_DISPATCH_CHECKPOINTS:
                assert driver.dispatch_count == 1
                assert len(unresolved) == 1
                assert unresolved[0].state.value in ("ACK", "UNCERTAIN")
            else:
                assert driver.dispatch_count == 0
                assert all(item.state.value == "FAILED" for item in unresolved)
                assert all(not receipt.unresolved for receipt in report.receipts)
                assert all(receipt.state == "FAILED" for receipt in report.receipts)
            # Lease is released and immediately reacquirable after every stop.
            _assert_lease_reacquirable(lock_path)
            # Recovery leaves no leaked PREPARED/ISSUING and resolves the issue cleanly.
            recovery = recover_with_report(
                scope,
                journal=journal,
                reconciler=lambda _receipt: {
                    "status": "verified",
                    "evidence_ref": "ev:stop-reconciled",
                },
            )
            assert recovery.issues == ()
            assert _unresolved(journal, scope) == []
            assert all(
                receipt.state.value not in ("PREPARED", "ISSUING")
                for receipt in journal.list_receipts(run_id)
            )


# ---------------------------------------------------------------------------
# Fake driver faults: refused stale/ambiguous, impossible preconditions,
# spoofed feedback, invalid verdicts and stale observation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [ErrorCode.STALE, ErrorCode.AMBIGUOUS])
async def test_fake_driver_refused_stale_or_ambiguous_does_one_fresh_read_and_replans(
    tmp_path: Path,
    code: ErrorCode,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    calls = {"dispatch": 0}

    def dispatch(driver: _TestDriver, intent: Intent) -> Result:
        del driver
        calls["dispatch"] += 1
        if calls["dispatch"] == 1:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=code,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref=None,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
        dispatch_fn=dispatch,
    )
    planner = _ScriptedPlanner([_fill_action(), _fill_action(), _finish_proposal])
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert driver.dispatch_count == 2
        assert planner.calls == 3
        assert len({context.observation.id for context in planner.contexts}) == 3
        assert len(driver.observations) >= 3
        assert _journal_states(journal) == ["FAILED", "VERIFIED"]


@pytest.mark.asyncio
async def test_impossible_precondition_hidden_target_blocks_with_zero_dispatch(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    hidden = Node(
        ref="n1",
        role="textbox",
        label="Field",
        enabled=True,
        visible=False,
        bounds=None,
        actions=["fill", "inspect"],
    )
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        nodes=[hidden],
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "hidden_target"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []


@pytest.mark.asyncio
async def test_spoofed_toast_never_verified_without_independent_readback(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def dispatch(driver: _TestDriver, intent: Intent) -> Result:
        del driver
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref="toast:saved",
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch,
        read_fn=_read_always_fail(clock),
    )
    planner = _ScriptedPlanner(default=_fill_action())
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "paused_repeated_failure"
        states = _journal_states(journal)
        assert states
        assert "VERIFIED" not in states
        assert all(receipt.state == "FAILED" for receipt in report.receipts)
        assert driver.dispatch_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_error"),
    [
        ("wrong_check_id", "verdict_check_id_mismatch"),
        ("missing_evidence", "verdict_missing_evidence_ref"),
        ("stale", "stale_verdict"),
        ("future", "future_verdict"),
        ("fail_state", "reader_fail"),
        ("unregistered_reader", "check_reader_not_registered"),
        ("unregistered_field", "check_field_not_registered"),
        ("image_only", "image_hash_is_not_evidence"),
    ],
)
async def test_verdict_validation_rejects_invalid_or_forged_feedback(
    case: str,
    expected_error: str,
) -> None:
    clock = FakeClock(10_000_000_000)
    scope = _scope()
    registry = _registry()
    check = _check()
    if case == "unregistered_reader":
        check = _check(reader="missing_reader")
    elif case == "unregistered_field":
        check = _check(field="missing_field")
    elif case == "image_only":
        check = _check(field="image_hash")
    task = _task(scope, checks=[check])
    now = clock.now_ns()
    expected = expected_check_id(check)
    verdict = Verdict(
        state=VerdictState.PASS,
        check_id=expected,
        evidence_ref="ev:pass",
        observed_ns=now,
    )
    if case == "wrong_check_id":
        verdict = Verdict(
            state=VerdictState.PASS,
            check_id="reader1.other",
            evidence_ref="ev:pass",
            observed_ns=now,
        )
    elif case == "missing_evidence":
        verdict = Verdict(
            state=VerdictState.PASS,
            check_id=expected,
            evidence_ref=None,
            observed_ns=now,
        )
    elif case == "stale":
        verdict = Verdict(
            state=VerdictState.PASS,
            check_id=expected,
            evidence_ref="ev:pass",
            observed_ns=now - 1,
        )
    elif case == "future":
        verdict = Verdict(
            state=VerdictState.PASS,
            check_id=expected,
            evidence_ref="ev:pass",
            observed_ns=now + 1,
        )
    elif case == "fail_state":
        verdict = Verdict(
            state=VerdictState.FAIL,
            check_id=expected,
            evidence_ref="ev:pass",
            observed_ns=now,
        )
    driver = _TestDriver(
        scope,
        clock,
        registry=registry,
        read_fn=lambda _driver, _check_obj, _index: verdict,
    )
    if case == "image_only":
        assert is_image_only_check(check)
        assert validate_check(check, task, registry) == "image_hash_is_not_evidence"
    result = await verify_checks(
        [check],
        driver=driver,
        task=task,
        registry=registry,
        clock=clock,
        not_before_ns=now - 1 if case != "stale" else now,
        wait_ns=1,
        attempt_once=True,
    )
    assert result.ok is False
    assert expected_error in result.errors or result.reason == expected_error


@pytest.mark.asyncio
async def test_stale_observation_older_than_five_seconds_rejected_without_dispatch(
    tmp_path: Path,
) -> None:
    clock = FakeClock(10_000_000_000)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        observed_offset_ns=5_000_000_001,
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "stale_observation"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []


@pytest.mark.asyncio
async def test_delayed_commit_polls_until_independent_check_settles(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def read(driver: _TestDriver, check: Check, call_index: int) -> Verdict:
        del driver
        now = clock.now_ns()
        check_id = expected_check_id(check)
        # Initial noop fails, fresh read passes, post-dispatch poll settles on attempt 2.
        if call_index == 1:
            return Verdict(
                state=VerdictState.FAIL,
                check_id=check_id,
                evidence_ref="ev:noop-fail",
                observed_ns=now,
            )
        if call_index == 3:
            return Verdict(
                state=VerdictState.FAIL,
                check_id=check_id,
                evidence_ref="ev:not-yet",
                observed_ns=now,
            )
        return Verdict(
            state=VerdictState.PASS,
            check_id=check_id,
            evidence_ref="ev:settled",
            observed_ns=now,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=read,
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
                verify_wait_ns=1_000_000_000,
            ),
            controller,
        )
    assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
    assert any(verdict.evidence_ref == "ev:settled" for verdict in report.verdicts)
    assert driver.read_count >= 4


@pytest.mark.asyncio
async def test_delayed_commit_wakes_on_bounded_event_bus_without_sleeping() -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    now = clock.now_ns()
    check = _check()
    expected = expected_check_id(check)
    bus = BoundedEventBus(clock=clock)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    state = {"calls": 0}

    async def read(check_obj: Check, deadline: int) -> Verdict:
        del deadline
        state["calls"] += 1
        if state["calls"] == 1:
            bus.publish_nowait("commit_settled", {"action_id": "a1"})
            return Verdict(
                state=VerdictState.FAIL,
                check_id=expected_check_id(check_obj),
                evidence_ref="ev:not-yet",
                observed_ns=clock.now_ns(),
            )
        return Verdict(
            state=VerdictState.PASS,
            check_id=expected_check_id(check_obj),
            evidence_ref="ev:event-settled",
            observed_ns=clock.now_ns(),
        )

    class _EventDriver:
        async def read(self, check_obj: Check, deadline: int) -> Verdict:
            return await read(check_obj, deadline)

    result = await verify_checks(
        [check],
        driver=cast(Any, _EventDriver()),
        task=task,
        registry=registry,
        clock=clock,
        not_before_ns=now,
        wait_ns=2_000_000_000,
        sleep=fake_sleep,
        event_bus=bus,
    )
    assert result.ok is True
    assert result.attempts == 2
    assert result.wake_source == "signal"
    assert sleeps == []
    assert bus.snapshot()[-1].kind == "commit_settled"
    assert expected == expected_check_id(check)


@pytest.mark.asyncio
async def test_verify_checks_event_bus_does_not_double_wait_poll_gaps() -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    now = clock.now_ns()
    check = _check()
    bus = BoundedEventBus(clock=clock)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    class _AlwaysFailDriver:
        async def read(self, check_obj: Check, deadline: int) -> Verdict:
            del deadline
            return Verdict(
                state=VerdictState.FAIL,
                check_id=expected_check_id(check_obj),
                evidence_ref="ev:not-yet",
                observed_ns=clock.now_ns(),
            )

    t0 = time.monotonic()
    result = await verify_checks(
        [check],
        driver=cast(Any, _AlwaysFailDriver()),
        task=task,
        registry=registry,
        clock=clock,
        not_before_ns=now,
        wait_ns=120_000_000,
        sleep=fake_sleep,
        event_bus=bus,
    )
    elapsed_s = time.monotonic() - t0
    assert result.ok is False
    # When event_bus.wait_for already waited the poll gap, sleep must not wait it again.
    assert sleeps == []
    assert elapsed_s < 0.25 + CI_DELAY_S


@pytest.mark.asyncio
async def test_verify_checks_irrelevant_events_do_not_consume_poll_attempts_or_cross_scope() -> (
    None
):
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    now = clock.now_ns()
    check = _check()
    bus = BoundedEventBus(clock=clock)
    state = {"calls": 0}

    async def read(check_obj: Check, deadline: int) -> Verdict:
        del deadline
        state["calls"] += 1
        if state["calls"] == 1:
            # Wrong run_id and wrong target must be ignored.
            bus.publish_nowait("state_changed", {"run_id": "other-run", "target": "win:101"})
            bus.publish_nowait("state_changed", {"run_id": "run-1", "target": "win:999"})
            # Burst of 10 matching-kind events before real state flips must not exhaust
            # the 200 ms poll budget (50/100/200 ms => only 3 poll attempts).
            for idx in range(10):
                bus.publish_nowait(
                    "state_changed", {"run_id": "run-1", "target": "win:101", "n": idx}
                )
        if state["calls"] < 6:
            if state["calls"] >= 2:
                bus.publish_nowait("state_changed", {"run_id": "run-1", "target": "win:101"})
            return Verdict(
                state=VerdictState.FAIL,
                check_id=expected_check_id(check_obj),
                evidence_ref="ev:pending",
                observed_ns=clock.now_ns(),
            )
        return Verdict(
            state=VerdictState.PASS,
            check_id=expected_check_id(check_obj),
            evidence_ref="ev:done",
            observed_ns=clock.now_ns(),
        )

    class _ScopedDriver:
        async def read(self, check_obj: Check, deadline: int) -> Verdict:
            return await read(check_obj, deadline)

    result = await verify_checks(
        [check],
        driver=cast(Any, _ScopedDriver()),
        task=task,
        registry=registry,
        clock=clock,
        not_before_ns=now,
        wait_ns=200_000_000,
        event_bus=bus,
        event_run_id="run-1",
        event_target="win:101",
    )
    assert result.ok is True
    assert result.wake_source == "signal"
    # With wait_ns=200 ms, max_attempts is 4; reaching read 6 proves signals did not burn attempts.
    assert state["calls"] == 6

    # Wrong-scope event alone must not wake wait_for early.
    wrong_bus = BoundedEventBus(clock=clock)
    wrong_bus.publish_nowait("state_changed", {"run_id": "other-run", "target": "win:101"})
    wrong_bus.publish_nowait("state_changed", {"run_id": "run-1", "target": "win:999"})
    matched = await wrong_bus.wait_for(
        {"state_changed"},
        since_seq=0,
        timeout_ns=20_000_000,
        clock=clock,
        run_id="run-1",
        target="win:101",
    )
    assert matched is None


# ---------------------------------------------------------------------------
# Unknown writes, reconciliation and crash recovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unknown_result", "exception"])
async def test_unknown_write_reconciled_complete_is_verified_without_replay(
    tmp_path: Path,
    mode: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def dispatch(driver: _TestDriver, intent: Intent) -> Result:
        del driver
        if mode == "exception":
            raise RuntimeError("synthetic post-dispatch crash")
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.UNKNOWN,
            code=ErrorCode.UNCERTAIN,
            effect=ResultEffect.POSSIBLE,
            evidence_ref=None,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    reconciled: list[Intent] = []

    def reconciler(intent: Intent, receipt: Any) -> Mapping[str, Any]:
        del receipt
        reconciled.append(intent)
        return {"status": "verified", "evidence_ref": "ev:reconciled-complete"}

    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                reconciler=reconciler,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert driver.dispatch_count == 1
        assert len(reconciled) == 1
        states = _journal_states(journal)
        assert states == ["VERIFIED"]
        assert all(receipt.state == "VERIFIED" for receipt in report.receipts)


@pytest.mark.asyncio
async def test_unknown_write_proven_absent_not_replayed_and_needs_review(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def dispatch(driver: _TestDriver, intent: Intent) -> Result:
        del driver
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.UNKNOWN,
            code=ErrorCode.UNCERTAIN,
            effect=ResultEffect.POSSIBLE,
            evidence_ref=None,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                reconciler=lambda _intent, _receipt: {
                    "status": "absent",
                    "evidence_ref": "ev:proven-absent",
                },
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.NEEDS_REVIEW
        assert report.reason == "reconciled_absent_no_replay"
        assert driver.dispatch_count == 1
        assert planner.calls == 1
        assert _journal_states(journal) == ["FAILED"]
        assert _unresolved(journal, scope) == []


@pytest.mark.asyncio
async def test_unknown_write_unresolved_moves_to_durable_blocked_review(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def dispatch(driver: _TestDriver, intent: Intent) -> Result:
        del driver
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.UNKNOWN,
            code=ErrorCode.UNCERTAIN,
            effect=ResultEffect.POSSIBLE,
            evidence_ref=None,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch,
        read_fn=_read_always_fail(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                reconciler=lambda _intent, _receipt: None,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.NEEDS_REVIEW
        assert report.reason == "unknown_write_requires_review"
        assert driver.dispatch_count == 1
        assert planner.calls == 1
        assert _journal_states(journal) == ["BLOCKED"]
        issues = recover(scope, journal=journal)
        assert len(issues) == 1
        assert issues[0].requires_review is True
        assert issues[0].reason == "manual_reconciliation_required"


def _write_intent(scope: Scope, clock: FakeClock, registry: FakeRegistry) -> Intent:
    observation = _observation(scope, observed_ns=clock.now_ns())
    return resolve_intent(
        _fill_step(),
        observation,
        _task(scope),
        registry=registry,
        epoch=0,
        action_id=new_uuid4(),
        deadline_ns=clock.now_ns() + 30_000_000_000,
        effect=Effect.DRAFT,
    )


@pytest.mark.asyncio
async def test_recover_crashed_issuing_receipt_requires_review_and_blocks_run(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    intent = _write_intent(scope, clock, registry)
    journal = _journal(tmp_path, clock)
    with journal:
        receipt = journal.begin(intent, profile="base", policy_rev=1)
        journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)
        issues = recover(scope, journal=journal)
        assert len(issues) == 1
        issue = issues[0]
        assert issue.action_id == receipt.id
        assert issue.state == "BLOCKED"
        assert issue.reason == "manual_reconciliation_required"
        assert issue.requires_review is True
        assert journal.get_receipt(receipt.id).state == ActionState.BLOCKED

        controller = StopController(clock=clock)
        authority = PermitAuthority(controller, clock=clock)
        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            read_fn=_read_always_pass(clock),
        )
        planner = _ScriptedPlanner([_finish_proposal])
        report = await run(
            _task(scope),
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.NEEDS_REVIEW
        assert report.reason == "unresolved_receipts"
        assert len(report.issues) == 1
        assert driver.observe_count == 0
        assert driver.dispatch_count == 0
        assert planner.calls == 0
        _assert_lease_reacquirable(_lock_path(tmp_path))


@pytest.mark.asyncio
async def test_recover_abandons_prepared_and_honors_stop_without_mutation(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    journal = _journal(tmp_path, clock)
    with journal:
        prepared_intent = _write_intent(scope, clock, registry)
        prepared = journal.begin(prepared_intent, profile="base", policy_rev=1)
        report = recover_with_report(scope, journal=journal)
        assert report.abandoned == (prepared.id,)
        assert report.issues == ()
        assert journal.get_receipt(prepared.id).state == ActionState.FAILED

        issuing_intent = _write_intent(scope, clock, registry)
        issuing = journal.begin(issuing_intent, profile="base", policy_rev=1)
        journal.advance(issuing.id, ActionState.PREPARED, ActionState.ISSUING)
        controller = StopController(clock=clock)
        controller.trip(StopReason.OPERATOR)
        stopped = recover_with_report(scope, journal=journal, stop=controller)
        assert stopped.skipped_due_to_stop is True
        assert len(stopped.issues) == 1
        assert stopped.issues[0].disposition == "skipped_due_to_stop"
        assert journal.get_receipt(issuing.id).state == ActionState.ISSUING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_state", "disposition"),
    [
        ("verified", ActionState.VERIFIED, "verified"),
        ("absent", ActionState.FAILED, "proven_absent"),
    ],
)
async def test_recover_reconciliation_proves_complete_or_absent(
    tmp_path: Path,
    status: str,
    expected_state: ActionState,
    disposition: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    intent = _write_intent(scope, clock, registry)
    journal = _journal(tmp_path, clock)
    with journal:
        receipt = journal.begin(intent, profile="base", policy_rev=1)
        journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)
        report = recover_with_report(
            scope,
            journal=journal,
            reconciler=lambda _receipt: {
                "status": status,
                "evidence_ref": "ev:recovered",
            },
        )
        assert report.issues == ()
        assert len(report.resolved) == 1
        assert report.resolved[0].disposition == disposition
        assert journal.get_receipt(receipt.id).state == expected_state


# ---------------------------------------------------------------------------
# Stop/cancel around slow provider responses
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ignore_cancel", [False, True])
async def test_stop_after_late_provider_response_cancels_with_zero_dispatch(
    tmp_path: Path,
    ignore_cancel: bool,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    started = asyncio.Event()
    gate = asyncio.Event()
    planner = _ScriptedPlanner(
        [_fill_action(), _finish_proposal],
        gate=gate,
        started=started,
        ignore_cancel=ignore_cancel,
    )
    journal = _journal(tmp_path, clock)
    with journal:
        run_task = asyncio.create_task(
            run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=registry,
                    journal=journal,
                    planner=planner,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    lease_path=_lock_path(tmp_path),
                    sleep=_no_sleep,
                ),
                controller,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        controller.trip(StopReason.OPERATOR)
        gate.set()
        report = await asyncio.wait_for(run_task, timeout=2.0)
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason == "stop_latched"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
    _assert_lease_reacquirable(_lock_path(tmp_path))


# ---------------------------------------------------------------------------
# Approval, review invalidation, pause/wall semantics and one-shot permits
# ---------------------------------------------------------------------------


def _commit_fill_task(scope: Scope) -> Task:
    return _task(scope)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_mode", ["missing", "none"])
async def test_unapproved_commit_is_blocked_with_zero_dispatch(
    tmp_path: Path,
    provider_mode: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    kwargs: dict[str, Any] = {}
    if provider_mode == "none":
        kwargs["approval_provider"] = lambda _intent, _decision: None
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
                **kwargs,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "approval_required"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
        assert authority.live_permit_count == 0


@pytest.mark.asyncio
async def test_operator_editing_slot_during_review_invalidates_approval_zero_dispatch(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                approval_provider=_approval_provider(authority, edit_task=task),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "task_changed_after_review"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []


@pytest.mark.asyncio
async def test_approval_expires_at_thirty_seconds_zero_dispatch(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                approval_provider=_approval_provider(
                    authority,
                    clock=clock,
                    advance_ns=APPROVAL_EXPIRY_NS + 1,
                ),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "approval_expired"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
        assert report.wall_ns >= APPROVAL_EXPIRY_NS


@pytest.mark.asyncio
async def test_approval_wait_pauses_active_clock_but_wall_limit_still_enforced(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    caps = BudgetCaps(max_active_ns=1_000_000_000)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                approval_provider=_approval_provider(
                    authority,
                    clock=clock,
                    advance_ns=10_000_000_000,
                ),
                budget=BudgetTracker(caps, mono_ns=clock.now_ns),
                hard_wall_ns=20_000_000_000,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.active_ns < 1_000_000_000
        assert report.wall_ns >= 10_000_000_000
        assert driver.dispatch_count == 1


@pytest.mark.asyncio
async def test_wall_limit_exceeded_during_approval_wait_cancels_zero_dispatch(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    caps = BudgetCaps(max_active_ns=60_000_000_000)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                approval_provider=_approval_provider(
                    authority,
                    clock=clock,
                    advance_ns=6_000_000_000,
                ),
                budget=BudgetTracker(caps, mono_ns=clock.now_ns),
                hard_wall_ns=5_000_000_000,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason == "wall_limit_exceeded"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
    _assert_lease_reacquirable(_lock_path(tmp_path))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["grant", "predispatch"])
async def test_stale_grant_or_predispatch_revocation_during_review_blocks_dispatch(
    tmp_path: Path,
    mode: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    state = {"revoked": False}
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )

    def after_confirm() -> None:
        state["revoked"] = True

    def grant_provider(_task: Task, _observation: Observation | None) -> Any:
        if state["revoked"]:
            return Grant(profile="base", revoked=True)
        return None

    def predispatch_check(_intent: Intent, _observation: Observation, _task: Task) -> bool:
        return not state["revoked"]

    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                approval_provider=_approval_provider(authority, after_confirm=after_confirm),
                grant_provider=grant_provider if mode == "grant" else None,
                predispatch_check=predispatch_check if mode == "predispatch" else None,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == ("grant_revoked" if mode == "grant" else "predispatch_check_failed")
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["policy_revision", "data"])
async def test_policy_or_data_changed_after_review_blocks_dispatch(
    tmp_path: Path,
    mutation: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    state = {"changed": False}

    def surface_fn(
        driver: _TestDriver,
        observation: Observation,
        surface_scope: Scope,
        intent: Intent,
        surface_task: Task,
    ) -> Surface:
        del driver, surface_task
        profile = load_profile()
        if mutation == "policy_revision" and state["changed"]:
            profile = replace(profile, policy_revision=2)
        targets = _default_surface_targets(observation)
        if mutation == "data" and state["changed"]:
            targets["n1"] = replace(
                targets["n1"],
                label="Changed field",
                display_target="Changed field",
            )
        operation = OperationSpec(
            id="browser.fill",
            effect=Effect.COMMIT,
            reversible=False,
            known_effect=True,
            role="textbox",
        )
        return _make_surface(
            scope=surface_scope,
            observation=observation,
            intent=intent,
            task=task,
            controller=controller,
            authority=authority,
            profile=profile,
            targets=targets,
            operation=operation,
            slot_bindings={"value": "value"},
        )

    def after_confirm() -> None:
        state["changed"] = True

    driver = _ConcreteTestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
        surface_fn=surface_fn,
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                approval_provider=_approval_provider(authority, after_confirm=after_confirm),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "policy_changed_after_review"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
        assert driver.policy_surface_calls >= 2


@pytest.mark.asyncio
async def test_fake_driver_permit_consumed_exactly_once(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
    assert driver.dispatch_count == 1
    assert len(driver.permits) == 1
    permit = driver.permits[0]
    assert isinstance(permit, Permit)
    assert permit.consumed is True
    assert driver.permits_consumed_at_dispatch == [True]
    assert authority.live_permit_count == 0
    intent = driver.intents[0]
    with pytest.raises(PermitError):
        authority.consume(permit, intent, intent.epoch)


@dataclass
class _ToolkitEnv:
    base: Path
    root: Path
    descriptor: WorkspaceDescriptor
    scope: Scope
    journal: Journal
    controller: StopController
    authority: PermitAuthority
    toolkit: Toolkit
    knowledge: KnowledgeRegistry
    runtime: SkillRuntimeContext
    task: Task
    command: ExplicitSkillCommand


def _toolkit_env(
    base: Path,
    clock: FakeClock,
    *,
    dest: str = "drafts/controller.txt",
    body: str = "controller draft body\n",
    budget_caps: BudgetCaps | None = None,
) -> _ToolkitEnv:
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    root = base / "workspace"
    (root / "drafts").mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    os.chmod(root / "drafts", 0o700)
    descriptor = WorkspaceDescriptor(id="ws1", root=root, draft_dir="drafts")
    journal = Journal(
        data_dir=base / "journal",
        keychain=FakeKeychain(),
        allowed_roots=[root],
        privacy_hardening=False,
        mono_ns=clock.now_ns,
        budget_caps=budget_caps,
    )
    scope = _scope(origins=(), roots=[str(root)], account="tenant-tools-test")
    profile = load_tools_profile().isolated_demo(workspaces=[descriptor])
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    toolkit = Toolkit(
        profile,
        controller=controller,
        authority=authority,
        clock=clock,
        journal=journal,
    )
    knowledge = KnowledgeRegistry(base / "data", clock=lambda: NOW)
    knowledge.install_builtin(
        "workspace.create_draft",
        scope=scope,
        operator=local_operator(),
        activate=True,
        contract_registry=toolkit.registry,
    )
    runtime = SkillRuntimeContext(
        scope=scope,
        profile_version="workspace.draft@1",
        locale="en-US",
        bundle_id="deskagent.workspace.fixture",
        grant=Grant(profile="workspace.draft"),
        now_utc=lambda: NOW,
    )
    task = _task(
        scope,
        profile="workspace.draft",
        slots={
            "dest": _slot(dest, origin=SlotOrigin.USER),
            "body": _slot(body, origin=SlotOrigin.TRUSTED_READ),
        },
        checks=[
            _check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="content",
                op=CheckOp.EQ,
                expected_slot="body",
            ),
            _check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="exists",
                op=CheckOp.EXISTS,
            ),
        ],
        allow=("workspace.create_draft", "workspace.read_text"),
    )
    command = ExplicitSkillCommand(
        task_id=task.id, scope_id=scope.id, skill_name="workspace.create_draft"
    )
    return _ToolkitEnv(
        base=base,
        root=root,
        descriptor=descriptor,
        scope=scope,
        journal=journal,
        controller=controller,
        authority=authority,
        toolkit=toolkit,
        knowledge=knowledge,
        runtime=runtime,
        task=task,
        command=command,
    )


@pytest.mark.asyncio
async def test_concrete_toolkit_driver_permit_consumed_exactly_once(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    env = _toolkit_env(tmp_path / "concrete", clock)
    original_dispatch = env.toolkit.dispatch
    captured: list[tuple[Intent, object]] = []

    async def wrapped_dispatch(intent: Intent, permit: object) -> Result:
        captured.append((intent, permit))
        return await original_dispatch(intent, permit)

    cast(Any, env.toolkit).dispatch = wrapped_dispatch
    task = _task(
        env.scope,
        profile="workspace.draft",
        slots={
            "dest": _slot("drafts/permit.txt", origin=SlotOrigin.USER),
            "body": _slot("permit body\n", origin=SlotOrigin.TRUSTED_READ),
        },
        checks=[
            _check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="content",
                op=CheckOp.EQ,
                expected_slot="body",
            ),
            _check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="exists",
                op=CheckOp.EXISTS,
            ),
        ],
        allow=("workspace.create_draft", "workspace.read_text"),
    )
    step = Step(
        op=StepOp.INVOKE,
        target="workspace.create_draft",
        args=[
            StepArg(name="dest", slot="dest"),
            StepArg(name="body", slot="body"),
        ],
        x=None,
        y=None,
    )
    try:
        report = await run(
            task,
            RuntimePorts(
                scope=env.scope,
                driver=env.toolkit,
                registry=env.toolkit.registry,
                journal=env.journal,
                direct_step=step,
                clock=clock,
                controller=env.controller,
                authority=env.authority,
                lease_path=_lock_path(tmp_path, "concrete.lock"),
                sleep=_no_sleep,
            ),
            env.controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
    finally:
        await env.toolkit.close()
        env.knowledge.close()
        env.journal.close()
    assert len(captured) == 1
    intent, permit = captured[0]
    assert isinstance(permit, Permit)
    assert permit.consumed is True
    assert env.authority.live_permit_count == 0
    with pytest.raises(PermitError):
        env.authority.consume(permit, intent, intent.epoch)
    assert (env.root / "drafts" / "permit.txt").read_text(encoding="utf-8") == "permit body\n"


# ---------------------------------------------------------------------------
# Budgets, caps, loop exhaustion, repeated failure and batch/lane rules
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provider_request_cap_blocks_before_planner_call_and_dispatch(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner(default=_fill_action())
    tracker = BudgetTracker(BudgetCaps(max_requests=0), mono_ns=clock.now_ns)
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                budget=tracker,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "budget_exhausted"
        assert planner.calls == 0
        assert driver.dispatch_count == 0
        assert report.provider_requests == 0
        assert journal.list_receipts() == []


@pytest.mark.asyncio
async def test_provider_request_cap_one_allows_single_call_then_blocks(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    tracker = BudgetTracker(BudgetCaps(max_requests=1), mono_ns=clock.now_ns)
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                budget=tracker,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "budget_exhausted"
        assert planner.calls == 1
        assert driver.dispatch_count == 1
        assert report.provider_requests == 1
    assert report.guard_trace


@pytest.mark.asyncio
async def test_primitive_cap_blocks_before_journal_or_side_effect(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    tracker = BudgetTracker(BudgetCaps(max_primitives=0), mono_ns=clock.now_ns)
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                budget=tracker,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "budget_exhausted"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
        assert report.primitives == 0


@pytest.mark.asyncio
async def test_skill_primitive_cap_blocks_before_skill_dispatch_and_side_effect(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    env = _toolkit_env(tmp_path / "skill-cap", clock, budget_caps=BudgetCaps(max_primitives=0))
    try:
        report = await run(
            env.task,
            RuntimePorts(
                scope=env.scope,
                driver=env.toolkit,
                registry=env.toolkit.registry,
                journal=env.journal,
                knowledge=env.knowledge,
                skill_runtime=env.runtime,
                explicit_skill=env.command,
                clock=clock,
                controller=env.controller,
                authority=env.authority,
                lease_path=_lock_path(tmp_path, "skill-cap.lock"),
                sleep=_no_sleep,
            ),
            env.controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "budget_exhausted"
        assert report.dispatches == 0
        assert not (env.root / "drafts" / "controller.txt").exists()
        assert env.journal.list_receipts() == []
    finally:
        await env.toolkit.close()
        env.knowledge.close()
        env.journal.close()


@pytest.mark.asyncio
async def test_active_time_cap_blocks_with_zero_dispatch(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def observe(driver: _TestDriver) -> None:
        del driver
        clock.advance(2_000_000_000)
        return None

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        observe_fn=observe,
        read_fn=_read_fail_first_pass(clock),
    )
    tracker = BudgetTracker(BudgetCaps(max_active_ns=1_000_000_000), mono_ns=clock.now_ns)
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                budget=tracker,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "budget_exhausted"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []


@pytest.mark.asyncio
async def test_hard_ten_minute_wall_limit_cancels_zero_dispatch(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def observe(driver: _TestDriver) -> None:
        del driver
        clock.advance(HARD_WALL_NS + 1)
        return None

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        observe_fn=observe,
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason == "wall_limit_exceeded"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
        assert report.wall_ns >= HARD_WALL_NS
    _assert_lease_reacquirable(_lock_path(tmp_path))


@pytest.mark.asyncio
async def test_loop_exhaustion_max_cycles_blocks_loop_exhausted(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner(default=_fill_action())
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                max_cycles=2,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "loop_exhausted"
        assert planner.calls == 2
        assert driver.dispatch_count == 2


@pytest.mark.asyncio
async def test_repeated_identical_failure_pauses_after_two(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_always_fail(clock),
    )
    planner = _ScriptedPlanner(default=_fill_action())
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "paused_repeated_failure"
        assert planner.calls == 2
        assert driver.dispatch_count == 2
        assert _journal_states(journal) == ["FAILED", "FAILED"]


@pytest.mark.asyncio
async def test_consequential_batch_must_be_alone_zero_dispatch(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner(
        [
            lambda context: _act_proposal(context, [_fill_step("n1"), _click_step("n2")]),
            _finish_proposal,
        ]
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "consequential_must_be_alone"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []


@pytest.mark.asyncio
async def test_same_surface_reversible_batch_executes_and_verifies(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner(
        [
            lambda context: _act_proposal(
                context,
                [_fill_step("n1"), _fill_step("n2")],
            ),
            _finish_proposal,
        ]
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert driver.dispatch_count == 2
        assert _journal_states(journal) == ["VERIFIED", "VERIFIED"]


@pytest.mark.asyncio
async def test_batch_surface_mismatch_rejected_zero_dispatch() -> None:
    from deskagent.runtime.executor import StepRefused

    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    node1 = Node(
        ref="n1",
        role="textbox",
        label="Field",
        enabled=True,
        visible=True,
        bounds=None,
        actions=["fill"],
    )
    node2 = Node(
        ref="n2",
        role="textbox",
        label="Other",
        enabled=True,
        visible=True,
        bounds=None,
        actions=["fill"],
    )
    obs1 = _observation(scope, obs_id="obs1", observed_ns=clock.now_ns(), nodes=[node1, node2])
    obs2 = _observation(
        scope,
        obs_id="obs2",
        revision=2,
        observed_ns=clock.now_ns(),
        nodes=[node1, node2],
    )
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        nodes=[node1, node2],
    )

    def select(step: Step, _observation_obj: Observation, _task: Task) -> Any:
        if step.target == "n2":
            return (driver, obs2)
        return driver

    tracker = BudgetTracker(BudgetCaps(), mono_ns=clock.now_ns)
    guard = BudgetGuard(
        clock=clock,
        tracker=tracker,
        run_id=RUN_ID,
        active_budget_ns=30_000_000_000,
        wall_budget_ns=600_000_000_000,
    )
    executor = Executor(
        task,
        scope,
        driver,
        registry=registry,
        controller=controller,
        authority=authority,
        clock=clock,
        journal=None,
        driver_owns_journal=False,
        budget=tracker,
        budget_guard=guard,
        run_id=RUN_ID,
        driver_for_step=select,
    )
    with pytest.raises(StepRefused) as caught:
        await executor.execute_batch(
            [
                ExecutionTemplate(step=_fill_step("n1")),
                ExecutionTemplate(step=_fill_step("n2")),
            ],
            obs1,
        )
    assert caught.value.reason == "batch_surface_mismatch"
    assert driver.dispatch_count == 0


@pytest.mark.asyncio
async def test_batch_aborts_and_drops_remaining_steps_when_observation_changed(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    bus = BoundedEventBus(clock=clock)

    def dispatch(driver: _TestDriver, intent: Intent) -> Result:
        del intent
        assert driver.last_observation is not None
        driver.last_observation = driver.last_observation.model_copy(
            update={"id": "obs-changed", "revision": driver.last_observation.revision + 1}
        )
        return Result(
            action_id=driver.intents[-1].action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref="ev:first",
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner(
        [
            lambda context: _act_proposal(
                context,
                [_fill_step("n1"), _fill_step("n2")],
            ),
            _finish_proposal,
        ]
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                event_bus=bus,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert driver.dispatch_count == 1
        assert driver.resolve_count == 2
        assert driver.permits and driver.permits[0] is not None
        assert len(driver.permits) == 1
        assert _journal_states(journal) == ["VERIFIED"]
        assert any(event.kind == "batch_aborted" for event in bus.snapshot())


class _FailingReader:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.calls: list[Check] = []

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        self.calls.append(check)
        return Verdict(
            state=VerdictState.FAIL,
            check_id=expected_check_id(check),
            evidence_ref="ev:fail",
            observed_ns=self.clock.now_ns(),
        )

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        return _observation(scope, observed_ns=self.clock.now_ns())

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_cross_lane_partial_save_never_verified(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    env = _toolkit_env(tmp_path / "cross-lane", clock)
    extra_registry = FakeRegistry()
    extra_registry.register_reader("orders_reader", fields=("selected",))
    failing_reader = _FailingReader(clock)
    primary = _TestDriver(
        scope=env.scope,
        clock=clock,
        registry=extra_registry,
        lane=Lane.BROWSER,
        surface="page",
        nodes=[],
        read_fn=_read_always_fail(clock),
        policy_profile=load_profile(REPO_ROOT / "profiles" / "tools.json"),
    )
    task = _task(
        env.scope,
        profile="workspace.draft",
        slots={
            "dest": _slot("drafts/partial.txt", origin=SlotOrigin.USER),
            "body": _slot("partial body\n", origin=SlotOrigin.TRUSTED_READ),
        },
        checks=[
            _check(
                reader="workspace_reader",
                subject="workspace:draft",
                field="content",
                op=CheckOp.EQ,
                expected_slot="body",
            ),
            _check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
            ),
        ],
        allow=("workspace.create_draft", "workspace.read_text"),
    )
    step = Step(
        op=StepOp.INVOKE,
        target="workspace.create_draft",
        args=[
            StepArg(name="dest", slot="dest"),
            StepArg(name="body", slot="body"),
        ],
        x=None,
        y=None,
    )
    try:
        report = await run(
            task,
            RuntimePorts(
                scope=env.scope,
                driver=primary,
                registry=extra_registry,
                journal=env.journal,
                lane_drivers={Lane.TOOL: env.toolkit},
                readers={"orders_reader": failing_reader},
                direct_step=step,
                clock=clock,
                controller=env.controller,
                authority=env.authority,
                lease_path=_lock_path(tmp_path, "cross.lock"),
                sleep=_no_sleep,
            ),
            env.controller,
        )
        assert report.status != TerminalStatus.VERIFIED
        assert report.status in (TerminalStatus.BLOCKED, TerminalStatus.NEEDS_REVIEW)
        assert primary.dispatch_count == 0
        assert env.toolkit.last_observation is not None
        assert failing_reader.calls
        target = env.root / "drafts" / "partial.txt"
        assert target.read_text(encoding="utf-8") == "partial body\n"
    finally:
        await env.toolkit.close()
        env.knowledge.close()
        env.journal.close()


# ---------------------------------------------------------------------------
# Guard parity across planner, direct and skill paths
# ---------------------------------------------------------------------------


async def _run_simple_path(
    tmp_path: Path,
    path: str,
    *,
    effects: Mapping[StepOp, Effect] | None = None,
    observed_offset_ns: int = 0,
    read_fn: Callable[[FakeClock], ReadHook] | None = None,
    approval: bool = False,
    max_primitives: int | None = None,
    planner: Any | None = None,
    start_ns: int = CLOCK_START,
) -> tuple[Any, _TestDriver, Journal, FakeClock]:
    clock = FakeClock(start_ns)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    reader = read_fn(clock) if read_fn is not None else _read_fail_first_pass(clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects=effects,
        observed_offset_ns=observed_offset_ns,
        read_fn=reader,
    )
    journal = _journal(tmp_path, clock, name=f"parity-{path}")
    tracker = (
        BudgetTracker(BudgetCaps(max_primitives=max_primitives), mono_ns=clock.now_ns)
        if max_primitives is not None
        else None
    )
    ports_kwargs: dict[str, Any] = {}
    if planner is not None:
        ports_kwargs["planner"] = planner
    else:
        ports_kwargs["planner"] = _ScriptedPlanner([_fill_action(), _finish_proposal])
    if path == "direct":
        ports_kwargs["direct_step"] = _fill_step()
        ports_kwargs.pop("planner")
    if approval:
        ports_kwargs["approval_provider"] = _approval_provider(authority)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                budget=tracker,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path, f"parity-{path}.lock"),
                sleep=_no_sleep,
                **ports_kwargs,
            ),
            controller,
        )
    return report, driver, journal, clock


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["planner", "direct"])
async def test_guard_parity_unapproved_commit_zero_dispatch(
    tmp_path: Path,
    path: str,
) -> None:
    report, driver, _journal_obj, _clock = await _run_simple_path(
        tmp_path,
        path,
        effects={StepOp.FILL: Effect.COMMIT},
    )
    assert report.status == TerminalStatus.BLOCKED
    assert report.reason == "approval_required"
    assert driver.dispatch_count == 0
    assert driver.resolve_count == 1
    assert driver.calls.index("observe") < driver.calls.index("resolve")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["planner", "direct"])
async def test_guard_parity_stale_evidence_never_success(
    tmp_path: Path,
    path: str,
) -> None:
    report, driver, _journal_obj, _clock = await _run_simple_path(
        tmp_path,
        path,
        observed_offset_ns=5_000_000_001,
        start_ns=10_000_000_000,
        read_fn=_read_always_fail,
        planner=_ScriptedPlanner(default=_fill_action()),
    )
    assert report.status == TerminalStatus.BLOCKED
    assert report.reason in ("stale_observation", "paused_repeated_failure")
    assert driver.dispatch_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["planner", "direct"])
async def test_guard_parity_fresh_read_required_before_write(
    tmp_path: Path,
    path: str,
) -> None:
    def wrong_fresh(clock: FakeClock) -> ReadHook:
        def read(driver: _TestDriver, check: Check, call_index: int) -> Verdict:
            del driver
            now = clock.now_ns()
            if call_index == 1:
                return Verdict(
                    state=VerdictState.FAIL,
                    check_id=expected_check_id(check),
                    evidence_ref="ev:fail",
                    observed_ns=now,
                )
            return Verdict(
                state=VerdictState.PASS,
                check_id="reader1.wrong",
                evidence_ref="ev:wrong",
                observed_ns=now,
            )

        return read

    report, driver, _journal_obj, _clock = await _run_simple_path(
        tmp_path,
        path,
        read_fn=wrong_fresh,
        planner=_ScriptedPlanner(default=_fill_action()),
    )
    assert report.status == TerminalStatus.BLOCKED
    assert report.reason in ("fresh_read_invalid", "stale_observation", "paused_repeated_failure")
    assert driver.dispatch_count == 0
    assert driver.read_count >= 2


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["planner", "direct"])
async def test_guard_parity_budget_refusal_zero_dispatch(
    tmp_path: Path,
    path: str,
) -> None:
    report, driver, _journal_obj, _clock = await _run_simple_path(
        tmp_path,
        path,
        max_primitives=0,
    )
    assert report.status == TerminalStatus.BLOCKED
    assert report.reason == "budget_exhausted"
    assert driver.dispatch_count == 0


@pytest.mark.asyncio
async def test_guard_parity_success_call_order_and_guard_trace(tmp_path: Path) -> None:
    planner_report, planner_driver, _pj, _pc = await _run_simple_path(
        tmp_path,
        "planner",
    )
    direct_report, direct_driver, _dj, _dc = await _run_simple_path(
        tmp_path,
        "direct",
    )
    for report, driver in ((planner_report, planner_driver), (direct_report, direct_driver)):
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert driver.dispatch_count == 1
        calls = driver.calls
        first_observe = calls.index("observe")
        resolve_index = calls.index("resolve")
        dispatch_index = calls.index("dispatch")
        assert first_observe < resolve_index < dispatch_index
        fresh_reads = [
            index
            for index, name in enumerate(calls)
            if name == "read" and resolve_index < index < dispatch_index
        ]
        assert fresh_reads, calls
        assert any(name == "read" and index > dispatch_index for index, name in enumerate(calls)), (
            calls
        )
    planner_trace = list(planner_report.guard_trace)
    direct_trace = list(direct_report.guard_trace)
    assert "planner" in planner_trace
    assert "planner" not in direct_trace
    assert planner_trace.index("planner") < planner_trace.index("validate_step")
    tail = (
        "validate_step",
        "prepare",
        "resolved",
        "classified",
        "fresh_read",
        "prepared",
        "issuing",
        "dispatch_start",
        "dispatch_returned",
        "ack",
        "verify_start",
        "verify_poll",
    )
    for trace in (direct_trace, planner_trace):
        start = trace.index("validate_step")
        filtered = [name for name in trace[start:] if name in tail]
        positions = [tail.index(name) for name in filtered]
        assert positions == sorted(positions)
    direct_ordered = list(
        dict.fromkeys(
            name for name in direct_trace[direct_trace.index("validate_step") :] if name in tail
        )
    )
    planner_ordered = list(
        dict.fromkeys(
            name for name in planner_trace[planner_trace.index("validate_step") :] if name in tail
        )
    )
    assert direct_ordered == planner_ordered
    assert [name for name in tail if name in direct_trace] == direct_ordered


@dataclass(frozen=True)
class _SkillParityFixture:
    scope: Scope
    task: Task
    registry: FakeRegistry
    knowledge: KnowledgeRegistry
    runtime: SkillRuntimeContext
    command: ExplicitSkillCommand


_SELECT_MAP: dict[str, Any] = {
    "v": 1,
    "app": "orders",
    "fingerprint": {
        "profile_version": "orders.search@1",
        "origin": "$scope_origin",
        "bundle_id": None,
        "account_scope": "$scope",
        "locale": "en-US",
        "app_build": None,
        "required_anchors": ["select_order"],
    },
    "screens": [
        {
            "id": "orders.list",
            "entry": True,
            "anchors": [
                {
                    "id": "select_order",
                    "role": None,
                    "name": None,
                    "ancestor": None,
                    "operation": "orders.select",
                    "params": ["record"],
                }
            ],
            "allowed_transitions": [],
            "destinations": {},
        }
    ],
    "checks": {
        "selected": {
            "kind": "reader",
            "fact": None,
            "op": "exists",
            "value": None,
            "slot": None,
            "anchor": None,
            "state": None,
            "reader": "orders_reader",
            "subject": "orders:selection",
            "field": "selected",
        }
    },
}

_SELECT_SKILL: dict[str, Any] = {
    "v": 1,
    "name": "orders.select_order",
    "version": 1,
    "entry": "orders.list",
    "inputs": {"record": "text"},
    "steps": [
        {
            "op": "invoke",
            "anchor": "select_order",
            "bind": {"record": "record"},
            "check": "selected",
        }
    ],
    "post": ["selected"],
    "on_failure": "stop_refresh",
}


def _skill_parity_fixture(
    tmp_path: Path,
    *,
    rules: Sequence[Rule] = (),
    trusted_facts: Mapping[str, Any] | None = None,
) -> _SkillParityFixture:
    scope = _scope(origins=("http://127.0.0.1:18765",))
    registry = FakeRegistry()
    registry.register_reader(
        "orders_reader",
        fields=("selected", "record_id", "tenant", "confirmed"),
    )
    registry.register_operation("orders.select", params=("record",))
    knowledge = KnowledgeRegistry(tmp_path / "data", clock=lambda: NOW)
    operator = local_operator()
    installed = knowledge.install_bundle(
        parse_map(json.dumps(_SELECT_MAP)),
        tuple(rules),
        parse_skill(json.dumps(_SELECT_SKILL)),
        scope=scope,
        operator=operator,
        review_ref="review:test:select",
        contract_registry=registry,
    )
    knowledge.activate(installed.digest, scope=scope, operator=operator)
    task = _task(
        scope,
        profile="orders.search",
        slots={"record": _slot("synthetic-record")},
        checks=[
            _check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
            )
        ],
        allow=("orders.select",),
    )
    runtime = SkillRuntimeContext(
        scope=scope,
        profile_version="orders.search@1",
        locale="en-US",
        origin=scope.origins[0],
        grant=Grant(profile="orders.search"),
        trusted_facts=dict(trusted_facts or {}),
        now_utc=lambda: NOW,
    )
    command = ExplicitSkillCommand(
        task_id=task.id,
        scope_id=scope.id,
        skill_name="orders.select_order",
    )
    return _SkillParityFixture(
        scope=scope,
        task=task,
        registry=registry,
        knowledge=knowledge,
        runtime=runtime,
        command=command,
    )


async def _run_skill_parity(
    tmp_path: Path,
    fixture: _SkillParityFixture,
    *,
    approval: bool,
    max_primitives: int | None = None,
    read_fn: Callable[[FakeClock], ReadHook] | None = None,
    checkpoints: list[str] | None = None,
) -> tuple[Any, _TestDriver, FakeClock]:
    clock = FakeClock(CLOCK_START)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope=fixture.scope,
        clock=clock,
        controller=controller,
        authority=authority,
        registry=fixture.registry,
        lane=Lane.BROWSER,
        surface="orders",
        facts={"title": "Orders", "screen": "orders.list"},
        policy_profile=load_profile(REPO_ROOT / "profiles" / "orders.json"),
        read_fn=read_fn(clock) if read_fn is not None else _read_fail_first_pass(clock),
    )
    tracker = (
        BudgetTracker(BudgetCaps(max_primitives=max_primitives), mono_ns=clock.now_ns)
        if max_primitives is not None
        else None
    )
    ports = RuntimePorts(
        scope=fixture.scope,
        driver=driver,
        registry=fixture.registry,
        knowledge=fixture.knowledge,
        skill_runtime=fixture.runtime,
        explicit_skill=fixture.command,
        budget=tracker,
        clock=clock,
        controller=controller,
        authority=authority,
        lease_path=_lock_path(tmp_path),
        sleep=_no_sleep,
    )
    if checkpoints is not None:
        ports.checkpoint = checkpoints.append
    if approval:
        ports.approval_provider = _approval_provider(authority)
    report = await run(fixture.task, ports, controller)
    return report, driver, clock


@pytest.mark.asyncio
async def test_skill_path_unapproved_commit_zero_dispatch(tmp_path: Path) -> None:
    fixture = _skill_parity_fixture(tmp_path)
    try:
        report, driver, _clock = await _run_skill_parity(
            tmp_path / "lock-unapproved",
            fixture,
            approval=False,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "approval_required"
        assert driver.dispatch_count == 0
    finally:
        fixture.knowledge.close()


@pytest.mark.asyncio
async def test_skill_path_budget_refusal_zero_dispatch(tmp_path: Path) -> None:
    fixture = _skill_parity_fixture(tmp_path)
    try:
        report, driver, _clock = await _run_skill_parity(
            tmp_path / "lock-budget",
            fixture,
            approval=True,
            max_primitives=0,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "budget_exhausted"
        assert driver.dispatch_count == 0
    finally:
        fixture.knowledge.close()


@pytest.mark.asyncio
async def test_skill_path_call_order_fresh_read_and_guard_trace(tmp_path: Path) -> None:
    fixture = _skill_parity_fixture(tmp_path)
    checkpoints: list[str] = []
    try:
        report, driver, _clock = await _run_skill_parity(
            tmp_path / "lock-success",
            fixture,
            approval=True,
            checkpoints=checkpoints,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert driver.dispatch_count == 1
        calls = driver.calls
        first_observe = calls.index("observe")
        resolve_index = calls.index("resolve")
        dispatch_index = calls.index("dispatch")
        assert first_observe < resolve_index < dispatch_index
        assert any(
            name == "read" and resolve_index < index < dispatch_index
            for index, name in enumerate(calls)
        ), calls
        assert any(name == "read" and index > dispatch_index for index, name in enumerate(calls)), (
            calls
        )
        trace = list(report.guard_trace)
        assert "skill" in trace
        assert checkpoints.index("skill_observe") < checkpoints.index("skill_observed")
        assert checkpoints.index("skill_observed") < checkpoints.index("skill_dispatch")
        assert checkpoints.index("skill_dispatch") < checkpoints.index("skill_dispatched")
    finally:
        fixture.knowledge.close()


@pytest.mark.asyncio
async def test_skill_path_stale_or_wrong_postcondition_verdict_never_succeeds(
    tmp_path: Path,
) -> None:
    fixture = _skill_parity_fixture(tmp_path)

    def wrong_after_fresh(clock: FakeClock) -> ReadHook:
        def read(driver: _TestDriver, check: Check, call_index: int) -> Verdict:
            del driver
            now = clock.now_ns()
            if call_index == 2:
                return Verdict(
                    state=VerdictState.PASS,
                    check_id=expected_check_id(check),
                    evidence_ref="ev:fresh",
                    observed_ns=now,
                )
            return Verdict(
                state=VerdictState.PASS,
                check_id="orders_reader.wrong",
                evidence_ref="ev:wrong",
                observed_ns=now,
            )

        return read

    try:
        report, driver, _clock = await _run_skill_parity(
            tmp_path / "lock-wrong",
            fixture,
            approval=True,
            read_fn=wrong_after_fresh,
        )
        assert report.status != TerminalStatus.VERIFIED
        assert report.status in (TerminalStatus.NEEDS_REVIEW, TerminalStatus.BLOCKED)
        assert driver.dispatch_count == 1
    finally:
        fixture.knowledge.close()


# ---------------------------------------------------------------------------
# Scripted FakePlanner and real official SDK with mock HTTP transport
# ---------------------------------------------------------------------------


def _constant_obs_driver(
    scope: Scope,
    clock: FakeClock,
    registry: FakeRegistry,
    controller: StopController,
    authority: PermitAuthority,
    *,
    run_id: str = RUN_ID,
) -> _TestDriver:
    def observe(_driver: _TestDriver) -> Observation:
        return _observation(
            scope,
            obs_id="obs1",
            run_id=run_id,
            observed_ns=clock.now_ns(),
        )

    return _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        run_id=run_id,
        observe_fn=observe,
        read_fn=_read_fail_first_pass(clock),
    )


@pytest.mark.asyncio
async def test_scripted_fake_planner_controller_integration(tmp_path: Path) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _constant_obs_driver(scope, clock, registry, controller, authority)
    proposal_fill = Proposal(
        v=1,
        observation="obs1",
        mode=Mode.ACT,
        message=None,
        steps=[_fill_step()],
    )
    proposal_finish = Proposal(
        v=1,
        observation="obs1",
        mode=Mode.FINISH,
        message=None,
        steps=[],
    )
    planner = FakePlanner([proposal_fill, proposal_finish])
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.planner_calls == 2
        assert report.provider_requests == 2
        assert report.dispatches == 1
        assert len(planner.contexts) == 2
        context = cast(PlannerContext, planner.contexts[0][0])
        assert context.provenance == "controller"
        assert context.observation.id == "obs1"
        assert _journal_states(journal) == ["VERIFIED"]
    assert report.guard_trace.index("planner") < report.guard_trace.index("validate_step")


class _MockStream(httpx2.AsyncByteStream):
    def __init__(self, chunks: Sequence[bytes]) -> None:
        self._chunks = list(chunks)
        self.closed = False

    async def __aiter__(self) -> Any:
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class _MockProvider:
    def __init__(self, payloads: Sequence[Mapping[str, Any]]) -> None:
        self.payloads: deque[Mapping[str, Any]] = deque(payloads)
        self.count_requests: list[str] = []
        self.message_requests: list[str] = []
        self.transport = httpx2.MockTransport(self._handle)

    @staticmethod
    def _sse(payload: Mapping[str, Any], message_id: str) -> bytes:
        tool_input = json.dumps(payload, separators=(",", ":"))
        events: list[tuple[str, Mapping[str, Any]]] = [
            (
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": message_id,
                        "type": "message",
                        "role": "assistant",
                        "model": prompt_module.MODEL,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": 10,
                            "cache_creation_input_tokens": 200,
                            "cache_read_input_tokens": 100,
                            "output_tokens": 0,
                        },
                    },
                },
            ),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": f"toolu_{message_id}",
                        "name": prompt_module.TOOL_NAME,
                        "input": {},
                    },
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": tool_input,
                    },
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": 20},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
        return b"".join(
            f"event: {name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n".encode()
            for name, data in events
        )

    async def _handle(self, request: httpx2.Request) -> httpx2.Response:
        path = str(request.url).split("?", 1)[0]
        if path.endswith("/v1/messages/count_tokens"):
            self.count_requests.append(path)
            return httpx2.Response(
                200,
                json={"input_tokens": 512},
                headers={"request-id": f"req_count_{len(self.count_requests)}"},
            )
        if path.endswith("/v1/messages"):
            index = len(self.message_requests)
            self.message_requests.append(path)
            if not self.payloads:
                raise AssertionError("unexpected extra provider message request")
            payload = self.payloads.popleft()
            sse = self._sse(payload, f"msg_ctrl_{index}")
            stream = _MockStream([sse])
            return httpx2.Response(
                200,
                headers={
                    "content-type": "text/event-stream; charset=utf-8",
                    "request-id": f"req_ctrl_{index}",
                },
                stream=stream,
            )
        raise AssertionError(f"unexpected provider path {path!r}")


@pytest.mark.asyncio
async def test_real_anthropic_planner_mock_sse_integrates_usage_and_budget(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _constant_obs_driver(scope, clock, registry, controller, authority)
    payload_act = {
        "v": 1,
        "observation": "obs1",
        "mode": "act",
        "message": None,
        "steps": [
            {
                "op": "fill",
                "target": "n1",
                "args": [{"name": "value", "slot": "value"}],
                "x": None,
                "y": None,
            }
        ],
    }
    payload_finish = {
        "v": 1,
        "observation": "obs1",
        "mode": "finish",
        "message": None,
        "steps": [],
    }
    provider = _MockProvider([payload_act, payload_finish])
    journal = _journal(tmp_path, clock)
    planner = AnthropicPlanner(
        run_id=RUN_ID,
        journal=journal,
        env={"ANTHROPIC_API_KEY": API_KEY},
        controller=controller,
        clock=clock,
        transport=provider.transport,
        sleep=lambda _seconds: asyncio.sleep(0),
    )
    try:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
                run_id=RUN_ID,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.run_id == RUN_ID
        assert report.planner_calls == 2
        assert report.dispatches == 1
        assert report.provider_requests == 2
        assert report.cost_micro_usd == 74
        assert report.confirmed_cost_micro_usd == 74
        assert len(provider.message_requests) == 2
        assert len(provider.count_requests) >= 1
        usage = journal.list_usage(RUN_ID)
        assert len(usage) == 2
        assert all(record.run_id == RUN_ID for record in usage)
        assert all(record.cost_micro_usd == 37 for record in usage)
        events = journal.events(RUN_ID)
        assert sum(1 for event in events if event.kind == "provider_start") == 2
        assert sum(1 for event in events if event.kind == "provider_plan_ready") == 2
        assert "provider_plan_ready" in report.timings_ns
        assert _journal_states(journal) == ["VERIFIED"]
        assert planner.fixed_prefix_tokens is not None
    finally:
        await planner.aclose()
        journal.close()
    assert anthropic_client_module is not None
    assert inspect.isclass(AnthropicPlanner)


# ---------------------------------------------------------------------------
# Real disposable workflows: Chromium orders fixture and Toolkit workspace
# ---------------------------------------------------------------------------


async def _paced_sleep(_seconds: float) -> None:
    await asyncio.sleep(0.01)


@pytest.mark.browser
@pytest.mark.allow_loopback
@pytest.mark.asyncio
async def test_real_chromium_orders_builtin_through_controller_verifies_and_tears_down(
    tmp_path: Path,
) -> None:
    case = find_case("d01")
    fixture = start(case)
    driver: BrowserDriver | None = None
    registry: KnowledgeRegistry | None = None
    journal: Journal | None = None
    try:
        handle = fixture.public_handle()
        scope = handle.scope
        driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
        task = _task(
            scope,
            profile="orders.search",
            slots={"query": _slot(case.slot_text("query"), origin=SlotOrigin.USER)},
            checks=[
                _check(
                    reader="orders_search_reader",
                    subject="orders:search",
                    field="query",
                    op=CheckOp.EQ,
                    expected_slot="query",
                )
            ],
            allow=("orders.search", "orders.select"),
            deadline_ms=30_000,
        )
        registry = KnowledgeRegistry(tmp_path / "data", clock=lambda: NOW)
        registry.install_builtin(
            "orders.search",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=driver.registry,
        )
        runtime = SkillRuntimeContext(
            scope=scope,
            profile_version="orders.search@1",
            locale="en-US",
            origin=scope.origins[0],
            grant=Grant(profile="orders.search"),
            now_utc=lambda: NOW,
        )
        command = ExplicitSkillCommand(
            task_id=task.id,
            scope_id=scope.id,
            skill_name="orders.search",
        )
        journal = Journal(
            data_dir=tmp_path / "journal",
            keychain=FakeKeychain(),
            allowed_roots=(),
            privacy_hardening=False,
        )
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=driver.registry,
                journal=journal,
                knowledge=registry,
                skill_runtime=runtime,
                explicit_skill=command,
                lease_path=_lock_path(tmp_path),
                sleep=_paced_sleep,
            ),
            driver.controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.skill == "orders.search"
        assert len(report.receipts) == 2
        assert all(receipt.state == "VERIFIED" for receipt in report.receipts)
        durable = journal.list_receipts()
        assert len(durable) == 2
        assert all(receipt.state.value == "VERIFIED" for receipt in durable)
        events = fixture.events()
        assert sum(1 for event in events if event["kind"] == "search") == 1
        assert not any(event["kind"] in ("select", "selection_checked") for event in events)
        after_state = fixture.build_state()
        assert cast(dict[str, Any], after_state["orders"])["selection"] is None
    finally:
        if driver is not None:
            await driver.close()
        if registry is not None:
            registry.close()
        if journal is not None:
            journal.close()
        fixture.teardown()
    assert driver is not None and driver.closed is True
    assert registry is not None and registry.closed is True
    assert journal is not None
    with pytest.raises(StorageError):
        journal.list_receipts()
    assert not fixture.root.exists()


@pytest.mark.asyncio
async def test_real_toolkit_workspace_builtin_through_controller_single_journal_row(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    env = _toolkit_env(tmp_path / "real-toolkit", clock)
    try:
        report = await run(
            env.task,
            RuntimePorts(
                scope=env.scope,
                driver=env.toolkit,
                registry=env.toolkit.registry,
                journal=env.journal,
                knowledge=env.knowledge,
                skill_runtime=env.runtime,
                explicit_skill=env.command,
                clock=clock,
                controller=env.controller,
                authority=env.authority,
                lease_path=_lock_path(tmp_path, "toolkit.lock"),
                sleep=_no_sleep,
            ),
            env.controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.skill == "workspace.create_draft"
        target = env.root / "drafts" / "controller.txt"
        assert target.read_bytes() == b"controller draft body\n"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert len(report.receipts) == 1
        assert report.receipts[0].state == "VERIFIED"
        durable = env.journal.list_receipts()
        assert len(durable) == 1
        assert durable[0].state == ActionState.VERIFIED
        assert durable[0].id == report.receipts[0].action_id
        transitions = [
            event.fields
            for event in env.journal.events()
            if event.kind == "action_transition" and event.fields.get("action_id") == durable[0].id
        ]
        assert [fields.get("from_state") for fields in transitions] == [
            "PREPARED",
            "ISSUING",
            "ACK",
        ]
        assert [fields.get("to_state") for fields in transitions] == [
            "ISSUING",
            "ACK",
            "VERIFIED",
        ]
    finally:
        await env.toolkit.close()
        env.knowledge.close()
        env.journal.close()


# ---------------------------------------------------------------------------
# Worker contention, session lease safety and recovery locking
# ---------------------------------------------------------------------------


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    prefix = str(REPO_ROOT / "src")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{prefix}{os.pathsep}{existing}" if existing else prefix
    return env


async def test_second_competing_process_gets_session_locked_with_zero_side_effects(
    tmp_path: Path,
) -> None:
    lock_path = _lock_path(tmp_path, "shared-session.lock")
    script = (
        "import sys\n"
        "from deskagent.runtime.lease import acquire_session_lock\n"
        "lease = acquire_session_lock(sys.argv[1], owner='child-worker')\n"
        "print('LOCKED', flush=True)\n"
        "sys.stdin.readline()\n"
        "lease.release()\n"
        "print('RELEASED', flush=True)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_child_env(),
    )
    try:
        assert child.stdout is not None and child.stdin is not None and child.stderr is not None
        ready = child.stdout.readline().strip()
        if ready != "LOCKED":
            child.kill()
            raise AssertionError(f"child failed to lock: {ready!r} {child.stderr.read()}")
        clock = FakeClock(CLOCK_START)
        scope = _scope()
        registry = _registry()
        task = _task(scope)
        controller = StopController(clock=clock)
        authority = PermitAuthority(controller, clock=clock)
        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            read_fn=_read_always_pass(clock),
        )
        planner = _ScriptedPlanner([_finish_proposal])
        journal = _journal(tmp_path, clock)
        with journal:
            report = await run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=registry,
                    journal=journal,
                    planner=planner,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    lease_path=lock_path,
                    sleep=_no_sleep,
                ),
                controller,
            )
            assert report.status == TerminalStatus.BLOCKED
            assert report.reason == "session_locked"
            assert driver.observe_count == 0
            assert driver.dispatch_count == 0
            assert planner.calls == 0
            assert journal.list_receipts() == []
            recovery = recover_with_report(scope, journal=journal, lease_path=lock_path)
            assert recovery.issues
            assert recovery.issues[0].reason == "session_locked"
            assert journal.list_receipts() == []
        child.stdin.write("release\n")
        child.stdin.flush()
        assert child.stdout.readline().strip() == "RELEASED"
        assert child.wait(timeout=5) == 0
        _assert_lease_reacquirable(lock_path)
        driver2 = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            read_fn=_read_always_pass(clock),
        )
        report2 = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver2,
                registry=registry,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=lock_path,
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report2.status == TerminalStatus.VERIFIED
        assert report2.noop is True
        _assert_lease_reacquirable(lock_path)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_session_lease_refuses_symlink_and_unsafe_permissions(tmp_path: Path) -> None:
    safe_dir = tmp_path / "safe"
    safe_dir.mkdir(mode=0o700)
    os.chmod(safe_dir, 0o700)
    target = tmp_path / "target.txt"
    target.write_text("x", encoding="utf-8")
    link = safe_dir / "link.lock"
    link.symlink_to(target)
    with pytest.raises(SessionLockError):
        acquire_session_lock(link, owner="test")

    unsafe_dir = tmp_path / "unsafe"
    unsafe_dir.mkdir(mode=0o700)
    os.chmod(unsafe_dir, 0o777)
    with pytest.raises(SessionLockError):
        acquire_session_lock(unsafe_dir / "session.lock", owner="test")

    linked_dir = tmp_path / "linked-dir"
    linked_dir.symlink_to(safe_dir)
    with pytest.raises(SessionLockError):
        acquire_session_lock(linked_dir / "session.lock", owner="test")

    normal = safe_dir / "session.lock"
    lease = acquire_session_lock(normal, owner="test")
    try:
        assert lease.held is True
        info = os.stat(normal)
        assert stat.S_IMODE(info.st_mode) == 0o600
        metadata = lease.metadata()
        assert metadata["pid"] == os.getpid()
        assert metadata["owner"] == "test"
    finally:
        lease.release()
    assert bool(cast(Any, lease).held) is False
    escape_path = safe_dir / ".." / "escape.lock"
    with pytest.raises(SessionLeaseError):
        acquire_session_lock(escape_path, owner="test")


# ---------------------------------------------------------------------------
# macOS/desktop injected through ports; runtime core has zero platform imports
# ---------------------------------------------------------------------------


def test_runtime_core_imports_no_platform_or_desktop_driver_modules() -> None:
    runtime_dir = REPO_ROOT / "src" / "deskagent" / "runtime"
    files = sorted(runtime_dir.glob("*.py"))
    assert files
    forbidden_tops = {
        "platform",
        "ctypes",
        "AppKit",
        "Quartz",
        "objc",
        "Xlib",
        "win32api",
        "win32con",
        "macholib",
    }
    found: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                modules.append(node.module)
            for module in modules:
                root = module.split(".", 1)[0]
                if module.startswith("deskagent.drivers") or root in forbidden_tops:
                    found.append(f"{path.name}:{module}")
    assert found == []
    code = (
        "import json, sys, deskagent.runtime\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('deskagent.drivers'))))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=_child_env(),
        timeout=30,
        check=True,
    )
    assert json.loads(completed.stdout.strip()) == []


@pytest.mark.asyncio
async def test_injected_macos_style_driver_via_ports_verifies_physical_native_flow(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope(origins=(), account="tenant-desktop-test")
    registry = FakeRegistry()
    registry.register_reader("desktop_reader", fields=("exists",))
    task = _task(
        scope,
        profile="desktop.records",
        slots={"value": _slot("native value")},
        checks=[
            _check(
                reader="desktop_reader",
                subject="desktop:records",
                field="exists",
                op=CheckOp.EXISTS,
            )
        ],
        allow=("inspect", "fill", "desktop.search"),
    )
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    surfaces: list[Surface] = []
    desktop_profile = load_profile(REPO_ROOT / "profiles" / "desktop.json")

    def surface_fn(
        driver: _TestDriver,
        observation: Observation,
        surface_scope: Scope,
        intent: Intent,
        surface_task: Task,
    ) -> Surface:
        del driver, surface_task
        surface = _make_surface(
            scope=surface_scope,
            observation=observation,
            intent=intent,
            task=task,
            controller=controller,
            authority=authority,
            profile=desktop_profile,
            watchdog=WatchdogHealth.physical_ready(mode="native"),
            physical=True,
            slot_bindings={"value": "value"},
            operation=OperationSpec(
                id="desktop.search",
                effect=Effect.DRAFT,
                reversible=True,
                known_effect=True,
                role="textbox",
            ),
        )
        surfaces.append(surface)
        return surface

    driver = _MacStyleDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        lane=Lane.DESKTOP,
        surface="desktop",
        policy_profile=desktop_profile,
        read_fn=_read_fail_first_pass(clock),
        surface_fn=surface_fn,
    )
    assert inspect.iscoroutinefunction(driver.resolve) is False
    assert inspect.iscoroutinefunction(driver.dispatch) is True
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.dispatches == 1
        assert driver.dispatch_count == 1
        assert driver.permits_consumed_at_dispatch == [True]
        assert surfaces
        assert surfaces[0].physical is True
        assert surfaces[0].watchdog is not None
        assert surfaces[0].watchdog.mode == "native"
        assert surfaces[0].watchdog.interception_reliable is True
        assert _journal_states(journal) == ["VERIFIED"]
    assert driver.calls.index("observe") < driver.calls.index("resolve")
    assert driver.calls.index("resolve") < driver.calls.index("dispatch")
    assert driver.calls.index("dispatch") < max(
        index for index, name in enumerate(driver.calls) if name == "read"
    )


# ---------------------------------------------------------------------------
# External asyncio cancellation: observe, planner, dispatch and skill
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_cancel_during_observe_cancels_releases_lock_no_dispatch(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    async def observe_hook(driver: _TestDriver) -> None:
        del driver
        started.set()
        try:
            await gate.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return None

    started = asyncio.Event()
    gate = asyncio.Event()
    cancelled = asyncio.Event()
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        observe_fn=observe_hook,
    )
    planner = _ScriptedPlanner([_finish_proposal])
    journal = _journal(tmp_path, clock)
    with journal:
        task_obj = asyncio.create_task(
            run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=registry,
                    journal=journal,
                    planner=planner,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    lease_path=_lock_path(tmp_path),
                    sleep=_no_sleep,
                ),
                controller,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task_obj.cancel()
        report = await asyncio.wait_for(task_obj, timeout=2.0)
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason == "cancelled"
        assert driver.dispatch_count == 0
        assert planner.calls == 0
        assert journal.list_receipts() == []
    assert cancelled.is_set()
    _assert_lease_reacquirable(_lock_path(tmp_path))
    gate.set()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_external_cancel_during_planner_cancels_releases_lock_no_dispatch(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    started = asyncio.Event()
    gate = asyncio.Event()
    planner = _ScriptedPlanner(
        [_fill_action(), _finish_proposal],
        gate=gate,
        started=started,
    )
    journal = _journal(tmp_path, clock)
    with journal:
        task_obj = asyncio.create_task(
            run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=registry,
                    journal=journal,
                    planner=planner,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    lease_path=_lock_path(tmp_path),
                    sleep=_no_sleep,
                ),
                controller,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task_obj.cancel()
        report = await asyncio.wait_for(task_obj, timeout=2.0)
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason == "cancelled"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
    assert planner.cancelled >= 1
    _assert_lease_reacquirable(_lock_path(tmp_path))
    gate.set()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_external_cancel_during_dispatch_leaves_uncertain_not_verified(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    started = asyncio.Event()
    release = asyncio.Event()

    async def dispatch_hook(driver: _TestDriver, intent: Intent) -> Result:
        del driver
        started.set()
        await release.wait()
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref="ev:dispatched",
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch_hook,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    journal = _journal(tmp_path, clock)
    with journal:
        task_obj = asyncio.create_task(
            run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=registry,
                    journal=journal,
                    planner=planner,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    lease_path=_lock_path(tmp_path),
                    sleep=_no_sleep,
                ),
                controller,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task_obj.cancel()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        release.set()
        report = await asyncio.wait_for(task_obj, timeout=2.0)
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason == "stop_latched"
        assert driver.dispatch_count == 1
        assert len(report.receipts) == 1
        assert report.receipts[0].state == "UNCERTAIN"
        assert report.receipts[0].state != "VERIFIED"
        assert report.outstanding_actions == (report.receipts[0].action_id,)
        receipts = journal.list_receipts()
        assert len(receipts) == 1
        assert receipts[0].state == ActionState.UNCERTAIN
        assert authority.live_permit_count == 0
        assert len(driver.permits) == 1
        permit = driver.permits[0]
        assert isinstance(permit, Permit)
        assert permit.consumed is True
        intent = driver.intents[0]
        with pytest.raises(PermitError):
            authority.consume(permit, intent, intent.epoch)
    _assert_lease_reacquirable(_lock_path(tmp_path))


@pytest.mark.asyncio
async def test_external_cancel_during_skill_cancels_releases_lock_no_leaked_task(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    env = _toolkit_env(tmp_path / "cancel-skill", clock)
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    original_observe = env.toolkit.observe
    observe_calls = {"count": 0}

    async def wrapped_observe(scope: Scope, deadline: int) -> Observation:
        observe_calls["count"] += 1
        if observe_calls["count"] == 2:
            started.set()
            try:
                await release.wait()
            finally:
                finished.set()
        return await original_observe(scope, deadline)

    cast(Any, env.toolkit).observe = wrapped_observe
    try:
        task_obj = asyncio.create_task(
            run(
                env.task,
                RuntimePorts(
                    scope=env.scope,
                    driver=env.toolkit,
                    registry=env.toolkit.registry,
                    journal=env.journal,
                    knowledge=env.knowledge,
                    skill_runtime=env.runtime,
                    explicit_skill=env.command,
                    clock=clock,
                    controller=env.controller,
                    authority=env.authority,
                    lease_path=_lock_path(tmp_path, "cancel-skill.lock"),
                    sleep=_no_sleep,
                ),
                env.controller,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task_obj.cancel()
        await asyncio.sleep(0.05)
        release.set()
        report = await asyncio.wait_for(task_obj, timeout=2.0)
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason in ("stop_latched", "cancelled")
        assert report.dispatches == 0
        assert report.receipts == ()
        assert env.journal.list_receipts() == []
        assert not (env.root / "drafts" / "controller.txt").exists()
        assert finished.is_set()
    finally:
        release.set()
        await env.toolkit.close()
        env.knowledge.close()
        env.journal.close()
    _assert_lease_reacquirable(_lock_path(tmp_path, "cancel-skill.lock"))


@pytest.mark.asyncio
async def test_stop_while_dispatch_is_in_flight_remains_cancelled_with_uncertain_outstanding(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    started = asyncio.Event()
    release = asyncio.Event()

    async def dispatch_hook(driver: _TestDriver, intent: Intent) -> Result:
        del driver
        started.set()
        await release.wait()
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref="ev:issued",
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch_hook,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    journal = _journal(tmp_path, clock)
    with journal:
        run_task = asyncio.create_task(
            run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=registry,
                    journal=journal,
                    planner=planner,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    lease_path=_lock_path(tmp_path),
                    sleep=_no_sleep,
                ),
                controller,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        controller.trip(StopReason.OPERATOR)
        release.set()
        report = await asyncio.wait_for(run_task, timeout=2.0)
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason == "stop_latched"
        assert driver.dispatch_count == 1
        assert len(report.receipts) == 1
        assert report.receipts[0].state == "UNCERTAIN"
        assert report.receipts[0].state != "VERIFIED"
        assert report.outstanding_actions == (report.receipts[0].action_id,)
        assert _journal_states(journal) == ["UNCERTAIN"]
        assert not any("VERIFIED" in item for item in _journal_states(journal))
        recovery = recover_with_report(
            scope,
            journal=journal,
            reconciler=lambda _receipt: {
                "status": "verified",
                "evidence_ref": "ev:post-stop-reconciled",
            },
        )
        assert recovery.issues == ()
        assert _journal_states(journal) == ["VERIFIED"]
    _assert_lease_reacquirable(_lock_path(tmp_path))


_SKILL_CHECKPOINTS = (
    "skill_observe",
    "skill_observed",
    "skill_dispatch",
    "skill_dispatched",
)
_SKILL_POST_DISPATCH = frozenset({"skill_dispatched"})


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint_name", _SKILL_CHECKPOINTS)
async def test_stop_at_every_skill_checkpoint_100_iterations_reports_cancelled_and_recovers(
    tmp_path: Path,
    checkpoint_name: str,
) -> None:
    journal = _journal(tmp_path, FakeClock(CLOCK_START), name="skill-stop-journal")
    lock_path = _lock_path(tmp_path, "skill-stop.lock")
    with journal:
        for iteration in range(100):
            fixture = _skill_parity_fixture(tmp_path / f"iter-{iteration}")
            try:
                run_id = new_uuid4()
                clock = FakeClock(CLOCK_START)
                controller = StopController(clock=clock)
                authority = PermitAuthority(controller, clock=clock)
                driver = _TestDriver(
                    scope=fixture.scope,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    registry=fixture.registry,
                    lane=Lane.BROWSER,
                    surface="orders",
                    run_id=run_id,
                    facts={"title": "Orders", "screen": "orders.list"},
                    policy_profile=load_profile(REPO_ROOT / "profiles" / "orders.json"),
                    read_fn=_read_fail_first_pass(clock),
                )
                state: dict[str, Any] = {"dispatch_at_fence": None, "fired": False}

                def checkpoint(
                    name: str,
                    *,
                    target: str = checkpoint_name,
                    current_driver: _TestDriver = driver,
                    current_controller: StopController = controller,
                    tracker: dict[str, Any] = state,
                ) -> None:
                    if name == target and not tracker["fired"]:
                        tracker["fired"] = True
                        tracker["dispatch_at_fence"] = current_driver.dispatch_count
                        current_controller.trip(StopReason.OPERATOR)

                report = await run(
                    fixture.task,
                    RuntimePorts(
                        scope=fixture.scope,
                        driver=driver,
                        registry=fixture.registry,
                        journal=journal,
                        knowledge=fixture.knowledge,
                        skill_runtime=fixture.runtime,
                        explicit_skill=fixture.command,
                        approval_provider=_approval_provider(authority),
                        clock=clock,
                        controller=controller,
                        authority=authority,
                        lease_path=lock_path,
                        sleep=_no_sleep,
                        checkpoint=checkpoint,
                        run_id=run_id,
                    ),
                    controller,
                )
                assert state["fired"], f"skill checkpoint {checkpoint_name} was not reached"
                assert report.status == TerminalStatus.CANCELLED, (
                    checkpoint_name,
                    iteration,
                    report.reason,
                    report.receipts,
                )
                assert driver.dispatch_count == state["dispatch_at_fence"]
                assert driver.dispatch_count <= 1
                states = _journal_states(journal, run_id)
                assert "PREPARED" not in states
                assert "ISSUING" not in states
                unresolved = _unresolved(journal, fixture.scope)
                assert len(unresolved) <= 1
                if checkpoint_name in _SKILL_POST_DISPATCH:
                    assert driver.dispatch_count == 1
                    assert len(unresolved) == 1
                    assert unresolved[0].state.value in ("ACK", "UNCERTAIN")
                else:
                    assert driver.dispatch_count == 0
                    assert all(item.state.value == "FAILED" for item in unresolved)
                _assert_lease_reacquirable(lock_path)
                recovery = recover_with_report(
                    fixture.scope,
                    journal=journal,
                    reconciler=lambda _receipt: {
                        "status": "verified",
                        "evidence_ref": "ev:skill-stop-reconciled",
                    },
                )
                assert recovery.issues == ()
                assert _unresolved(journal, fixture.scope) == []
            finally:
                fixture.knowledge.close()


# ---------------------------------------------------------------------------
# Follow-up regressions: SessionLease claim semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_released_session_lease_is_rejected_without_observation_or_mutation(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_always_pass(clock),
    )
    planner = _ScriptedPlanner([_finish_proposal])
    lock_path = _lock_path(tmp_path, "released.lock")
    lease = acquire_session_lock(lock_path, owner="caller")
    lease.release()
    assert lease.held is False
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                lease=lease,
                clock=clock,
                controller=controller,
                authority=authority,
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "session_locked"
        assert driver.observe_count == 0
        assert driver.dispatch_count == 0
        assert planner.calls == 0
        assert journal.list_receipts() == []
    assert _lease_flags(lease) == (False, False)
    reacquired = acquire_session_lock(lock_path, owner="reacquire")
    try:
        assert reacquired.held is True
    finally:
        reacquired.release()


@pytest.mark.asyncio
async def test_concurrent_runs_sharing_live_lease_only_one_wins_and_caller_releases(
    tmp_path: Path,
) -> None:
    lease = acquire_session_lock(_lock_path(tmp_path, "shared-run.lock"), owner="caller")
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_observe(driver: _TestDriver) -> None:
        del driver
        started.set()
        await gate.wait()
        return None

    clock1 = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task1 = _task(scope)
    controller1 = StopController(clock=clock1)
    authority1 = PermitAuthority(controller1, clock=clock1)
    driver1 = _TestDriver(
        scope,
        clock1,
        controller=controller1,
        authority=authority1,
        registry=registry,
        observe_fn=slow_observe,
        read_fn=_read_always_pass(clock1),
    )
    journal = _journal(tmp_path, clock1)
    with journal:
        run1 = asyncio.create_task(
            run(
                task1,
                RuntimePorts(
                    scope=scope,
                    driver=driver1,
                    registry=registry,
                    journal=journal,
                    lease=lease,
                    clock=clock1,
                    controller=controller1,
                    authority=authority1,
                    sleep=_no_sleep,
                ),
                controller1,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert _lease_flags(lease) == (True, True)

        clock2 = FakeClock(CLOCK_START)
        task2 = _task(scope)
        controller2 = StopController(clock=clock2)
        authority2 = PermitAuthority(controller2, clock=clock2)
        driver2 = _TestDriver(
            scope,
            clock2,
            controller=controller2,
            authority=authority2,
            registry=registry,
            read_fn=_read_always_pass(clock2),
        )
        planner2 = _ScriptedPlanner([_finish_proposal])
        report2 = await run(
            task2,
            RuntimePorts(
                scope=scope,
                driver=driver2,
                registry=registry,
                planner=planner2,
                lease=lease,
                clock=clock2,
                controller=controller2,
                authority=authority2,
                sleep=_no_sleep,
            ),
            controller2,
        )
        assert report2.status == TerminalStatus.BLOCKED
        assert report2.reason == "session_locked"
        assert driver2.observe_count == 0
        assert driver2.dispatch_count == 0
        assert planner2.calls == 0
        assert _lease_flags(lease) == (True, True)

        gate.set()
        report1 = await asyncio.wait_for(run1, timeout=2.0)
        assert report1.status == TerminalStatus.VERIFIED
        assert report1.noop is True
    assert _lease_flags(lease) == (True, False)

    clock3 = FakeClock(CLOCK_START)
    task3 = _task(scope)
    controller3 = StopController(clock=clock3)
    authority3 = PermitAuthority(controller3, clock=clock3)
    driver3 = _TestDriver(
        scope,
        clock3,
        controller=controller3,
        authority=authority3,
        registry=registry,
        read_fn=_read_always_pass(clock3),
    )
    report3 = await run(
        task3,
        RuntimePorts(
            scope=scope,
            driver=driver3,
            registry=registry,
            lease=lease,
            clock=clock3,
            controller=controller3,
            authority=authority3,
            sleep=_no_sleep,
        ),
        controller3,
    )
    assert report3.status == TerminalStatus.VERIFIED
    assert report3.noop is True
    assert _lease_flags(lease) == (True, False)
    lease.release()
    assert _lease_flags(lease) == (False, False)


@pytest.mark.asyncio
async def test_releasing_claimed_lease_during_active_run_is_refused(tmp_path: Path) -> None:
    lease = acquire_session_lock(_lock_path(tmp_path, "claimed.lock"), owner="caller")
    started = asyncio.Event()
    gate = asyncio.Event()

    async def slow_observe(driver: _TestDriver) -> None:
        del driver
        started.set()
        await gate.wait()
        return None

    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        observe_fn=slow_observe,
        read_fn=_read_always_pass(clock),
    )
    run_task = asyncio.create_task(
        run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                lease=lease,
                clock=clock,
                controller=controller,
                authority=authority,
                sleep=_no_sleep,
            ),
            controller,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert _lease_flags(lease) == (True, True)
        with pytest.raises(SessionLockError):
            lease.release()
        assert _lease_flags(lease) == (True, True)
        gate.set()
        report = await asyncio.wait_for(run_task, timeout=2.0)
        assert report.status == TerminalStatus.VERIFIED
        assert _lease_flags(lease) == (True, False)
    finally:
        gate.set()
        if not run_task.done():
            await asyncio.wait_for(run_task, timeout=2.0)
        lease.release()
    assert _lease_flags(lease) == (False, False)


def test_session_lock_rejects_hard_linked_target_without_side_effects(tmp_path: Path) -> None:
    original = tmp_path / "original.txt"
    original.write_text("untouched-content", encoding="utf-8")
    os.chmod(original, 0o644)
    link = tmp_path / "hard-linked.lock"
    os.link(original, link)
    assert link.stat().st_nlink == 2
    with pytest.raises(SessionLockError):
        acquire_session_lock(link, owner="test-hardlink")
    assert original.read_text(encoding="utf-8") == "untouched-content"
    assert link.read_text(encoding="utf-8") == "untouched-content"
    assert stat.S_IMODE(original.stat().st_mode) == 0o644
    assert stat.S_IMODE(link.stat().st_mode) == 0o644
    assert original.stat().st_nlink == 2


def test_default_lock_path_is_stable_across_home_and_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pwd

    fake_home = tmp_path / "fake-account-home"
    fake_home.mkdir(mode=0o700)
    os.chmod(fake_home, 0o700)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_dir=str(fake_home)),
    )
    monkeypatch.setattr(sys, "platform", "linux")
    with monkeypatch.context() as context:
        context.setenv("HOME", str(tmp_path / "home-a"))
        linux_a = lease_module.default_lock_path()
        context.setenv("HOME", str(tmp_path / "home-b"))
        linux_b = lease_module.default_lock_path()
    assert linux_a == linux_b
    assert linux_a == fake_home / ".local" / "state" / "deskagent" / "session.lock"
    assert linux_a.parent.is_dir()
    assert stat.S_IMODE(linux_a.parent.stat().st_mode) == 0o700

    monkeypatch.setattr(sys, "platform", "darwin")
    with monkeypatch.context() as context:
        context.setenv("HOME", str(tmp_path / "home-c"))
        darwin_a = lease_module.default_lock_path()
        context.setenv("HOME", str(tmp_path / "home-d"))
        darwin_b = lease_module.default_lock_path()
    assert darwin_a == darwin_b
    assert darwin_a == (
        fake_home / "Library" / "Application Support" / "DeskAgent" / "session.lock"
    )
    assert darwin_a.parent.is_dir()
    assert stat.S_IMODE(darwin_a.parent.stat().st_mode) == 0o700
    assert not (tmp_path / "home-a").exists() or not (tmp_path / "home-a" / ".local").exists()


# ---------------------------------------------------------------------------
# Follow-up regressions: durable run terminal status/code binding
# ---------------------------------------------------------------------------


def _run_row(journal: Journal, run_id: str) -> tuple[str, str | None] | None:
    with journal.db.read_snapshot() as conn:
        row = conn.execute(
            "SELECT state, terminal_code FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
    if row is None:
        return None
    return (str(row["state"]), cast(str | None, row["terminal_code"]))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_row"),
    [
        ("noop", TerminalStatus.VERIFIED, ("COMPLETED", "OK")),
        ("blocked", TerminalStatus.BLOCKED, ("FAILED", "BLOCKED")),
        ("needs_review", TerminalStatus.NEEDS_REVIEW, ("FAILED", "UNCERTAIN")),
        ("failed", TerminalStatus.FAILED, ("FAILED", "REFUSAL")),
        ("cancelled_after_verified", TerminalStatus.CANCELLED, ("ABORTED", "INTERRUPTED")),
        ("blocked_after_verified", TerminalStatus.BLOCKED, ("FAILED", "BLOCKED")),
        ("needs_review_after_verified", TerminalStatus.NEEDS_REVIEW, ("FAILED", "UNCERTAIN")),
    ],
)
async def test_durable_run_row_status_and_terminal_code_binding(
    tmp_path: Path,
    mode: str,
    expected_status: TerminalStatus,
    expected_row: tuple[str, str],
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    run_id = new_uuid4()
    journal = _journal(tmp_path, clock, name=f"bound-{mode}")
    checkpoint: Callable[[str], Any] | None = None
    ports_kwargs: dict[str, Any] = {}
    if mode == "noop":
        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            run_id=run_id,
            read_fn=_read_always_pass(clock),
        )
    elif mode == "blocked":
        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            run_id=run_id,
            effects={StepOp.FILL: Effect.COMMIT},
            read_fn=_read_fail_first_pass(clock),
        )
        ports_kwargs["direct_step"] = _fill_step()
    elif mode == "needs_review":

        def dispatch_unknown(driver_obj: _TestDriver, intent: Intent) -> Result:
            del driver_obj
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.UNKNOWN,
                code=ErrorCode.UNCERTAIN,
                effect=ResultEffect.POSSIBLE,
                evidence_ref=None,
            )

        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            run_id=run_id,
            dispatch_fn=dispatch_unknown,
            read_fn=_read_always_fail(clock),
        )
        ports_kwargs["planner"] = _ScriptedPlanner([_fill_action()])
    elif mode == "failed":

        def boom(context: PlannerContext) -> Proposal:
            del context
            raise RuntimeError("synthetic planner failure")

        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            run_id=run_id,
            read_fn=_read_fail_first_pass(clock),
        )
        ports_kwargs["planner"] = _ScriptedPlanner([boom])
    elif mode == "cancelled_after_verified":
        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            run_id=run_id,
            read_fn=_read_fail_first_pass(clock),
        )
        ports_kwargs["planner"] = _ScriptedPlanner([_fill_action(), _finish_proposal])

        def stop_after_verified_observe(
            name: str,
            *,
            target_driver: _TestDriver = driver,
            target_controller: StopController = controller,
        ) -> None:
            if name == "observe" and target_driver.dispatch_count == 1:
                target_controller.trip(StopReason.OPERATOR)

        checkpoint = stop_after_verified_observe
    else:
        counter = {"value": 0}
        unknown_second = mode == "needs_review_after_verified"

        def dispatch_two(driver_obj: _TestDriver, intent: Intent) -> Result:
            del driver_obj
            counter["value"] += 1
            if unknown_second and counter["value"] == 2:
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.UNKNOWN,
                    code=ErrorCode.UNCERTAIN,
                    effect=ResultEffect.POSSIBLE,
                    evidence_ref=None,
                )
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.OK,
                code=ErrorCode.OK,
                effect=ResultEffect.CONFIRMED,
                evidence_ref="ev:ok",
            )

        reader: ReadHook
        if unknown_second:

            def read_fn(clock_obj: FakeClock) -> ReadHook:
                def _read(driver_obj: _TestDriver, check: Check, call_index: int) -> Verdict:
                    del driver_obj
                    now = clock_obj.now_ns()
                    if call_index in (1, 5):
                        return Verdict(
                            state=VerdictState.FAIL,
                            check_id=expected_check_id(check),
                            evidence_ref="ev:fail",
                            observed_ns=now,
                        )
                    return Verdict(
                        state=VerdictState.PASS,
                        check_id=expected_check_id(check),
                        evidence_ref="ev:pass",
                        observed_ns=now,
                    )

                return _read

            reader = read_fn(clock)
        else:
            reader = _read_fail_first_pass(clock)
        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            run_id=run_id,
            dispatch_fn=dispatch_two,
            read_fn=reader,
        )
        second_action = _click_action("n2") if mode == "blocked_after_verified" else _fill_action()
        ports_kwargs["planner"] = _ScriptedPlanner([_fill_action(), second_action])

    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path, f"bound-{mode}.lock"),
                sleep=_no_sleep,
                run_id=run_id,
                checkpoint=checkpoint,
                **ports_kwargs,
            ),
            controller,
        )
        assert report.status == expected_status, (mode, report.reason, report.receipts)
        assert _run_row(journal, report.run_id) == expected_row
        if expected_row[1] != "OK":
            assert _run_row(journal, report.run_id) != ("COMPLETED", "OK")
            assert _run_row(journal, report.run_id) != ("FAILED", "OK")
            assert _run_row(journal, report.run_id) != ("ABORTED", "OK")
        if mode in (
            "cancelled_after_verified",
            "blocked_after_verified",
            "needs_review_after_verified",
        ):
            assert any(
                receipt.state.value == "VERIFIED" for receipt in journal.list_receipts(run_id)
            )


# ---------------------------------------------------------------------------
# Follow-up regressions: strict reconciliation proof parsing
# ---------------------------------------------------------------------------


_REJECTED_RECONCILE_PROOFS: list[tuple[str, Any]] = [
    ("ok_possible", {"status": "ok", "effect": "possible", "evidence_ref": "ev:rej"}),
    ("ok_confirmed", {"status": "ok", "effect": "confirmed", "evidence_ref": "ev:rej"}),
    ("failed", {"status": "failed", "evidence_ref": "ev:rej"}),
    ("missing_evidence", {"status": "verified"}),
    ("empty_evidence", {"status": "verified", "evidence_ref": ""}),
    ("invalid_evidence", {"status": "verified", "evidence_ref": "http://bad.example/x"}),
    ("nonbool_confirmed_str", {"confirmed": "true", "evidence_ref": "ev:rej"}),
    ("nonbool_confirmed_int", {"confirmed": 1, "evidence_ref": "ev:rej"}),
    ("nonbool_proven_absent_str", {"proven_absent": "true", "evidence_ref": "ev:rej"}),
    ("nonbool_absent_int", {"absent": 1, "evidence_ref": "ev:rej"}),
    (
        "contradictory_verified_absent",
        {"status": "verified", "absent": True, "evidence_ref": "ev:rej"},
    ),
    (
        "contradictory_confirmed_proven_absent",
        {"confirmed": True, "proven_absent": True, "evidence_ref": "ev:rej"},
    ),
    (
        "verified_effect_possible",
        {"status": "verified", "effect": "possible", "evidence_ref": "ev:rej"},
    ),
    ("verified_effect_none", {"status": "verified", "effect": "none", "evidence_ref": "ev:rej"}),
    (
        "absent_effect_confirmed",
        {"status": "absent", "effect": "confirmed", "evidence_ref": "ev:rej"},
    ),
    (
        "mismatched_action_id",
        {"status": "verified", "evidence_ref": "ev:rej", "action_id": "other-action"},
    ),
    (
        "mismatched_receipt_id",
        {"status": "verified", "evidence_ref": "ev:rej", "receipt_id": "other-receipt"},
    ),
    (
        "conflicting_ids",
        {
            "status": "verified",
            "evidence_ref": "ev:rej",
            "action_id": "action-a",
            "receipt_id": "receipt-b",
        },
    ),
    (
        "mismatched_check_ref",
        {"status": "verified", "evidence_ref": "ev:rej", "check_ref": "ev:other"},
    ),
]

_ACCEPTED_RECONCILE_PROOFS: list[tuple[str, Any, str, str]] = [
    ("status_verified", {"status": "verified", "evidence_ref": "ev:ok"}, "verified", "ev:ok"),
    ("status_absent", {"status": "absent", "evidence_ref": "ev:ok"}, "absent", "ev:ok"),
    ("confirmed_true", {"confirmed": True, "evidence_ref": "ev:ok"}, "verified", "ev:ok"),
    (
        "proven_absent_true",
        {"proven_absent": True, "evidence_ref": "ev:ok"},
        "absent",
        "ev:ok",
    ),
    (
        "verified_effect_confirmed",
        {"status": "verified", "effect": "confirmed", "evidence_ref": "ev:ok"},
        "verified",
        "ev:ok",
    ),
    (
        "absent_effect_none",
        {"status": "absent", "effect": "none", "evidence_ref": "ev:ok"},
        "absent",
        "ev:ok",
    ),
    (
        "matching_identity",
        {
            "status": "verified",
            "evidence_ref": "ev:ok",
            "action_id": "expected-action",
            "check_ref": "ev:ok",
        },
        "verified",
        "ev:ok",
    ),
]


@pytest.mark.parametrize(
    ("case", "proof"), _REJECTED_RECONCILE_PROOFS, ids=[c for c, _ in _REJECTED_RECONCILE_PROOFS]
)
def test_parse_reconcile_proof_rejects_incomplete_or_contradictory_proofs(
    case: str,
    proof: Any,
) -> None:
    del case
    assert parse_reconcile_proof(proof, expected_action_id="expected-action") is None


@pytest.mark.parametrize(
    ("case", "proof", "kind", "evidence"),
    _ACCEPTED_RECONCILE_PROOFS,
    ids=[c for c, *_ in _ACCEPTED_RECONCILE_PROOFS],
)
def test_parse_reconcile_proof_preserves_explicit_safe_fixtures(
    case: str,
    proof: Any,
    kind: str,
    evidence: str,
) -> None:
    del case
    assert parse_reconcile_proof(proof, expected_action_id="expected-action") == (kind, evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "proof"),
    _REJECTED_RECONCILE_PROOFS,
    ids=[c for c, _ in _REJECTED_RECONCILE_PROOFS],
)
async def test_recover_rejects_invalid_reconcile_proofs_leaving_blocked_issue(
    tmp_path: Path,
    case: str,
    proof: Any,
) -> None:
    del case
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    intent = _write_intent(scope, clock, registry)
    journal = _journal(tmp_path, clock)
    with journal:
        receipt = journal.begin(intent, profile="base", policy_rev=1)
        journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)

        def reconciler(_receipt: Any, value: Any = proof) -> Any:
            return value

        report = recover_with_report(
            scope,
            journal=journal,
            reconciler=reconciler,
        )
        assert report.resolved == ()
        assert len(report.issues) == 1
        assert report.issues[0].requires_review is True
        state = journal.get_receipt(receipt.id).state
        assert state != ActionState.VERIFIED
        assert state == ActionState.BLOCKED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "proof"),
    _REJECTED_RECONCILE_PROOFS,
    ids=[c for c, _ in _REJECTED_RECONCILE_PROOFS],
)
async def test_executor_rejects_invalid_reconcile_proofs_without_verified_state(
    tmp_path: Path,
    case: str,
    proof: Any,
) -> None:
    del case
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def dispatch_unknown(driver_obj: _TestDriver, intent: Intent) -> Result:
        del driver_obj
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.UNKNOWN,
            code=ErrorCode.UNCERTAIN,
            effect=ResultEffect.POSSIBLE,
            evidence_ref=None,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch_unknown,
        read_fn=_read_always_fail(clock),
    )
    planner = _ScriptedPlanner([_fill_action()])
    journal = _journal(tmp_path, clock)

    def reconciler(_intent: Intent, _receipt: Any, value: Any = proof) -> Any:
        return value

    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                reconciler=reconciler,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status in (TerminalStatus.NEEDS_REVIEW, TerminalStatus.BLOCKED)
        assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
        assert _journal_states(journal) == ["BLOCKED"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "proof", "kind", "evidence"),
    _ACCEPTED_RECONCILE_PROOFS[:4],
    ids=[c for c, *_ in _ACCEPTED_RECONCILE_PROOFS[:4]],
)
async def test_recover_accepts_explicit_safe_reconcile_proof_fixtures(
    tmp_path: Path,
    case: str,
    proof: Any,
    kind: str,
    evidence: str,
) -> None:
    del case
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    intent = _write_intent(scope, clock, registry)
    journal = _journal(tmp_path, clock)
    with journal:
        receipt = journal.begin(intent, profile="base", policy_rev=1)
        journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)

        def reconciler(_receipt: Any, value: Any = proof) -> Any:
            return value

        report = recover_with_report(
            scope,
            journal=journal,
            reconciler=reconciler,
        )
        assert report.issues == ()
        assert len(report.resolved) == 1
        assert report.resolved[0].evidence_ref == evidence
        expected_state = ActionState.VERIFIED if kind == "verified" else ActionState.FAILED
        assert journal.get_receipt(receipt.id).state == expected_state


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "proof", "expected_status"),
    [
        (
            "confirmed_true",
            {"confirmed": True, "evidence_ref": "ev:ok"},
            TerminalStatus.VERIFIED,
        ),
        (
            "proven_absent_true",
            {"proven_absent": True, "evidence_ref": "ev:ok"},
            TerminalStatus.NEEDS_REVIEW,
        ),
    ],
    ids=["confirmed_true", "proven_absent_true"],
)
async def test_executor_accepts_confirmed_and_proven_absent_fixtures(
    tmp_path: Path,
    case: str,
    proof: Any,
    expected_status: TerminalStatus,
) -> None:
    del case
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def dispatch_unknown(driver_obj: _TestDriver, intent: Intent) -> Result:
        del driver_obj
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.UNKNOWN,
            code=ErrorCode.UNCERTAIN,
            effect=ResultEffect.POSSIBLE,
            evidence_ref=None,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch_unknown,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    journal = _journal(tmp_path, clock)

    def reconciler(_intent: Intent, _receipt: Any, value: Any = proof) -> Any:
        return value

    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                reconciler=reconciler,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == expected_status, (report.reason, report.receipts)
        if expected_status == TerminalStatus.VERIFIED:
            assert _journal_states(journal) == ["VERIFIED"]
        else:
            assert _journal_states(journal) == ["FAILED"]
            assert all(receipt.state != "VERIFIED" for receipt in report.receipts)


# ---------------------------------------------------------------------------
# Follow-up regressions: fail-closed precheck callbacks
# ---------------------------------------------------------------------------


_PRE_CHECK_VALUES: list[tuple[str, Any, bool]] = [
    ("none", None, False),
    ("zero", 0, False),
    ("empty", "", False),
    ("truthy_nonbool", object(), False),
    ("true", True, True),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "value", "allowed"),
    _PRE_CHECK_VALUES,
    ids=[c for c, _, _ in _PRE_CHECK_VALUES],
)
async def test_capabilities_check_requires_exact_boolean_true(
    tmp_path: Path,
    case: str,
    value: Any,
    allowed: bool,
) -> None:
    del case
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_always_pass(clock),
    )

    def capabilities_check(_task: Task, _scope: Scope, _driver: Any) -> Any:
        return value

    report = await run(
        task,
        RuntimePorts(
            scope=scope,
            driver=driver,
            registry=registry,
            capabilities_check=capabilities_check,
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=_lock_path(tmp_path),
            sleep=_no_sleep,
        ),
        controller,
    )
    if allowed:
        assert report.status == TerminalStatus.VERIFIED
        assert driver.observe_count == 1
    else:
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "capabilities_unavailable"
        assert driver.observe_count == 0
    assert driver.dispatch_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "value", "allowed"),
    _PRE_CHECK_VALUES,
    ids=[c for c, _, _ in _PRE_CHECK_VALUES],
)
async def test_profile_check_requires_exact_boolean_true(
    tmp_path: Path,
    case: str,
    value: Any,
    allowed: bool,
) -> None:
    del case
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_always_pass(clock),
    )

    def profile_check(_task: Task) -> Any:
        return value

    report = await run(
        task,
        RuntimePorts(
            scope=scope,
            driver=driver,
            registry=registry,
            profile_check=profile_check,
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=_lock_path(tmp_path),
            sleep=_no_sleep,
        ),
        controller,
    )
    if allowed:
        assert report.status == TerminalStatus.VERIFIED
        assert driver.observe_count == 1
    else:
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "unknown_profile"
        assert driver.observe_count == 0
    assert driver.dispatch_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "value", "allowed"),
    _PRE_CHECK_VALUES,
    ids=[c for c, _, _ in _PRE_CHECK_VALUES],
)
async def test_predispatch_check_requires_exact_boolean_true(
    tmp_path: Path,
    case: str,
    value: Any,
    allowed: bool,
) -> None:
    del case
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )

    def predispatch_check(_intent: Intent, _observation: Observation, _task: Task) -> Any:
        return value

    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                predispatch_check=predispatch_check,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        if allowed:
            assert report.status == TerminalStatus.VERIFIED
            assert driver.dispatch_count == 1
            assert _journal_states(journal) == ["VERIFIED"]
        else:
            assert report.status == TerminalStatus.BLOCKED
            assert report.reason == "predispatch_check_failed"
            assert driver.dispatch_count == 0
            assert journal.list_receipts() == []


# ---------------------------------------------------------------------------
# Follow-up regressions: driver-owned reconciler proof requirements
# ---------------------------------------------------------------------------


def _tool_outcome(
    receipt_id: str,
    *,
    state: str = "VERIFIED",
    result_status: str = "ok",
    effect: str = "confirmed",
    evidence: str = "ev:tool-ok",
    check_ref: str | None = "ev:tool-ok",
    include_check_ref: bool = True,
) -> Any:
    receipt_fields: dict[str, Any] = {"id": receipt_id, "state": state}
    if include_check_ref:
        receipt_fields["check_ref"] = check_ref
    return SimpleNamespace(
        receipt=SimpleNamespace(**receipt_fields),
        result=SimpleNamespace(
            status=result_status,
            effect=effect,
            evidence_ref=evidence,
        ),
    )


def _tool_outcome_variant(variant: str, actual_id: str) -> Any:
    if variant == "mismatched_action_id":
        return _tool_outcome("other-action-id")
    if variant == "wrong_state_issuing":
        return _tool_outcome(actual_id, state="ISSUING")
    if variant == "wrong_state_blocked":
        return _tool_outcome(actual_id, state="BLOCKED")
    if variant == "effect_possible":
        return _tool_outcome(actual_id, effect="possible")
    if variant == "effect_unknown":
        return _tool_outcome(actual_id, effect="unknown")
    if variant == "missing_check_ref":
        return _tool_outcome(actual_id, include_check_ref=False)
    if variant == "mismatched_check_ref":
        return _tool_outcome(actual_id, check_ref="ev:other")
    if variant == "matching_claim_durable_unverified":
        return _tool_outcome(actual_id)
    raise AssertionError(variant)


_TOOL_RECONCILE_REJECT_VARIANTS = (
    "mismatched_action_id",
    "wrong_state_issuing",
    "wrong_state_blocked",
    "effect_possible",
    "effect_unknown",
    "missing_check_ref",
    "mismatched_check_ref",
    "matching_claim_durable_unverified",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", _TOOL_RECONCILE_REJECT_VARIANTS)
async def test_executor_rejects_driver_tool_outcome_without_durable_verified_receipt(
    tmp_path: Path,
    variant: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def dispatch_unknown(driver_obj: _TestDriver, intent: Intent) -> Result:
        del driver_obj
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.UNKNOWN,
            code=ErrorCode.UNCERTAIN,
            effect=ResultEffect.POSSIBLE,
            evidence_ref=None,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch_unknown,
        read_fn=_read_always_fail(clock),
    )

    def reconcile(receipt_id: str) -> Any:
        return _tool_outcome_variant(variant, receipt_id)

    cast(Any, driver).reconcile = reconcile
    planner = _ScriptedPlanner([_fill_action()])
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status in (TerminalStatus.NEEDS_REVIEW, TerminalStatus.BLOCKED)
        assert driver.dispatch_count == 1
        assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
        durable = journal.list_receipts()
        assert len(durable) == 1
        assert durable[0].state != ActionState.VERIFIED


@pytest.mark.asyncio
async def test_executor_accepts_driver_tool_outcome_with_matching_durable_verified_receipt(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def dispatch_unknown(driver_obj: _TestDriver, intent: Intent) -> Result:
        del driver_obj
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.UNKNOWN,
            code=ErrorCode.UNCERTAIN,
            effect=ResultEffect.POSSIBLE,
            evidence_ref=None,
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch_unknown,
        read_fn=_read_fail_first_pass(clock),
    )
    journal = _journal(tmp_path, clock)

    def reconcile(receipt_id: str) -> Any:
        journal.advance(
            receipt_id,
            ActionState.UNCERTAIN,
            ActionState.VERIFIED,
            {
                "read_back": True,
                "evidence_ref": "ev:tool-ok",
                "code": "OK",
                "effect": "confirmed",
                "outcome": "verified",
            },
        )
        return _tool_outcome(receipt_id, evidence="ev:tool-ok", check_ref="ev:tool-ok")

    cast(Any, driver).reconcile = reconcile
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert driver.dispatch_count == 1
        assert _journal_states(journal) == ["VERIFIED"]
        assert report.receipts and report.receipts[0].state == "VERIFIED"


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", _TOOL_RECONCILE_REJECT_VARIANTS)
async def test_recover_rejects_driver_tool_outcome_without_durable_verified_receipt(
    tmp_path: Path,
    variant: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    intent = _write_intent(scope, clock, registry)
    journal = _journal(tmp_path, clock)
    with journal:
        receipt = journal.begin(intent, profile="base", policy_rev=1)
        journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)

        def reconciler(durable: Any) -> Any:
            return _tool_outcome_variant(variant, durable.id)

        report = recover_with_report(
            scope,
            journal=journal,
            reconciler=reconciler,
        )
        assert report.resolved == ()
        assert len(report.issues) == 1
        assert report.issues[0].requires_review is True
        assert journal.get_receipt(receipt.id).state != ActionState.VERIFIED


@pytest.mark.asyncio
async def test_recover_accepts_driver_tool_outcome_with_matching_durable_verified_receipt(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    intent = _write_intent(scope, clock, registry)
    journal = _journal(tmp_path, clock)
    with journal:
        receipt = journal.begin(intent, profile="base", policy_rev=1)
        journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)

        def reconciler(durable: Any) -> Any:
            journal.advance(
                durable.id,
                ActionState.ISSUING,
                ActionState.VERIFIED,
                {
                    "read_back": True,
                    "evidence_ref": "ev:tool-ok",
                    "code": "OK",
                    "effect": "confirmed",
                    "outcome": "verified",
                },
            )
            return _tool_outcome(durable.id, evidence="ev:tool-ok", check_ref="ev:tool-ok")

        report = recover_with_report(
            scope,
            journal=journal,
            reconciler=reconciler,
        )
        assert report.issues == ()
        assert len(report.resolved) == 1
        assert report.resolved[0].disposition == "verified"
        assert journal.get_receipt(receipt.id).state == ActionState.VERIFIED


# ---------------------------------------------------------------------------
# Follow-up regressions: cancellation robustness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_cancel_during_dispatch_trips_fence_and_keeps_caller_lease_held(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    lock_path = _lock_path(tmp_path, "caller-cancel.lock")
    lease = acquire_session_lock(lock_path, owner="caller")
    dispatch_started = asyncio.Event()
    dispatch_finished = asyncio.Event()

    async def dispatch_hook(driver_obj: _TestDriver, intent: Intent) -> Result:
        del driver_obj
        dispatch_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            dispatch_finished.set()
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref="ev:never",
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch_hook,
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    journal = _journal(tmp_path, clock)
    try:
        with journal:
            run_task = asyncio.create_task(
                run(
                    task,
                    RuntimePorts(
                        scope=scope,
                        driver=driver,
                        registry=registry,
                        journal=journal,
                        planner=planner,
                        lease=lease,
                        clock=clock,
                        controller=controller,
                        authority=authority,
                        sleep=_no_sleep,
                    ),
                    controller,
                )
            )
            await asyncio.wait_for(dispatch_started.wait(), timeout=2.0)
            assert _lease_flags(lease) == (True, True)
            run_task.cancel()
            deadline = asyncio.get_running_loop().time() + 0.5
            while not controller.stopped and asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.01)
            assert controller.stopped is True
            assert dispatch_finished.is_set() is False
            assert _lease_flags(lease) == (True, True)
            report = await asyncio.wait_for(run_task, timeout=3.0)
            assert dispatch_finished.is_set() is True
            assert report.status == TerminalStatus.CANCELLED
            assert report.reason in ("stop_latched", "cancelled")
            assert driver.dispatch_count == 1
            assert len(report.receipts) == 1
            assert report.receipts[0].state == "UNCERTAIN"
            assert report.outstanding_actions == (report.receipts[0].action_id,)
            assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
            assert _journal_states(journal) == ["UNCERTAIN"]
        assert _lease_flags(lease) == (True, False)
    finally:
        if "run_task" in locals() and not run_task.done():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(run_task, timeout=2.0)
        if lease.held:
            lease.release()
    assert _lease_flags(lease) == (False, False)


@pytest.mark.asyncio
async def test_inner_skill_task_self_cancel_returns_cancelled_without_spin_or_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import deskagent.runtime.controller as controller_module

    fixture = _skill_parity_fixture(tmp_path)
    clock = FakeClock(CLOCK_START)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope=fixture.scope,
        clock=clock,
        controller=controller,
        authority=authority,
        registry=fixture.registry,
        lane=Lane.BROWSER,
        surface="orders",
        facts={"title": "Orders", "screen": "orders.list"},
        policy_profile=load_profile(REPO_ROOT / "profiles" / "orders.json"),
        read_fn=_read_fail_first_pass(clock),
    )

    class _SelfCancellingSkillExecutor:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            del args, kwargs

        async def run(self, task: Task, *, command: ExplicitSkillCommand) -> Any:
            del task, command
            raise asyncio.CancelledError("self cancelled skill task")

    monkeypatch.setattr(controller_module, "SkillExecutor", _SelfCancellingSkillExecutor)
    journal = _journal(tmp_path, clock)
    lock_path = _lock_path(tmp_path, "self-cancel.lock")
    try:
        with journal:
            report = await asyncio.wait_for(
                run(
                    fixture.task,
                    RuntimePorts(
                        scope=fixture.scope,
                        driver=driver,
                        registry=fixture.registry,
                        journal=journal,
                        knowledge=fixture.knowledge,
                        skill_runtime=fixture.runtime,
                        explicit_skill=fixture.command,
                        clock=clock,
                        controller=controller,
                        authority=authority,
                        lease_path=lock_path,
                        sleep=_no_sleep,
                    ),
                    controller,
                ),
                timeout=1.0,
            )
            assert report.status == TerminalStatus.CANCELLED
            assert report.reason in ("cancelled", "stop_latched")
            assert driver.dispatch_count == 0
            assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
            assert journal.list_receipts() == []
        _assert_lease_reacquirable(lock_path)
    finally:
        fixture.knowledge.close()


# ---------------------------------------------------------------------------
# Follow-up regressions: real event-loop deadlines, timers and wakeups
# ---------------------------------------------------------------------------


def _real_clock() -> FakeClock:
    clock = FakeClock(CLOCK_START)
    clock.now_ns = time.monotonic_ns  # type: ignore[method-assign]
    return clock


def _blocked_async_callback(
    return_value: Any,
    *,
    controller: StopController | None = None,
    trip: bool = False,
    sleep_s: float = 10.0,
) -> tuple[Callable[..., Awaitable[Any]], asyncio.Event, asyncio.Event]:
    completed = asyncio.Event()
    cancelled = asyncio.Event()

    async def callback(*args: Any) -> Any:
        del args
        if trip and controller is not None:
            controller.trip(StopReason.OPERATOR)
        try:
            await asyncio.sleep(sleep_s)
            completed.set()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return return_value

    return callback, completed, cancelled


class _BlockedPlanner:
    def __init__(self, sleep_s: float = 10.0) -> None:
        self.sleep_s = sleep_s
        self.calls = 0
        self.completed = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def decide(self, context: PlannerContext, deadline: int) -> Proposal:
        del context, deadline
        self.calls += 1
        try:
            await asyncio.sleep(self.sleep_s)
            self.completed.set()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return Proposal(
            v=1,
            observation="unused",
            mode=Mode.FINISH,
            message=None,
            steps=[],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_reason"),
    [
        ("expiry", TerminalStatus.BLOCKED, "approval_expired"),
        ("wall", TerminalStatus.CANCELLED, "wall_limit_exceeded"),
        ("stop", TerminalStatus.CANCELLED, "stop_latched"),
    ],
)
async def test_real_time_blocked_approval_is_bounded_and_cleans_up(
    tmp_path: Path,
    mode: str,
    expected_status: TerminalStatus,
    expected_reason: str,
) -> None:
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    callback, completed, cancelled = _blocked_async_callback(
        None,
        controller=controller,
        trip=mode == "stop",
    )
    lock_path = _lock_path(tmp_path, f"approval-{mode}.lock")
    journal = _journal(tmp_path, clock)
    with journal:
        started = time.monotonic()
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                approval_provider=callback,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=lock_path,
                sleep=_no_sleep,
                approval_timeout_ns=40_000_000 if mode == "expiry" else 30_000_000_000,
                hard_wall_ns=90_000_000 if mode == "wall" else 600_000_000_000,
            ),
            controller,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 0.3 + CI_DELAY_S, elapsed
        assert report.status == expected_status, (report.reason, report.receipts)
        assert report.reason == expected_reason
        assert driver.dispatch_count == 0
        if mode == "expiry":
            assert report.receipts == ()
        assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
        assert journal.list_receipts() == []
    assert completed.is_set() is False
    await asyncio.sleep(0)
    assert cancelled.is_set() is True
    _assert_lease_reacquirable(lock_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["observe", "planner"])
async def test_real_time_blocked_observe_and_planner_bounded_by_hard_wall(
    tmp_path: Path,
    kind: str,
) -> None:
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    completed = asyncio.Event()
    cancelled = asyncio.Event()
    planner: Any = None

    async def blocked_observe(driver_obj: _TestDriver) -> None:
        del driver_obj
        try:
            await asyncio.sleep(10)
            completed.set()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        observe_fn=blocked_observe if kind == "observe" else None,
        read_fn=_read_fail_first_pass(clock),
    )
    ports_kwargs: dict[str, Any] = {}
    if kind == "planner":
        planner = _BlockedPlanner()
        ports_kwargs["planner"] = planner
    else:
        ports_kwargs["direct_step"] = _fill_step()
    lock_path = _lock_path(tmp_path, f"blocked-{kind}.lock")
    started = time.monotonic()
    report = await run(
        task,
        RuntimePorts(
            scope=scope,
            driver=driver,
            registry=registry,
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=lock_path,
            sleep=_no_sleep,
            hard_wall_ns=120_000_000,
            **ports_kwargs,
        ),
        controller,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.4 + CI_DELAY_S, elapsed
    assert report.status == TerminalStatus.CANCELLED
    assert report.reason == "wall_limit_exceeded"
    assert driver.dispatch_count == 0
    assert completed.is_set() is False
    await asyncio.sleep(0)
    if planner is not None:
        assert planner.completed.is_set() is False
        assert planner.cancelled.is_set() is True
    else:
        assert cancelled.is_set() is True
    _assert_lease_reacquirable(lock_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["profile", "capabilities"])
async def test_real_time_blocked_prechecks_bounded_by_hard_wall(
    tmp_path: Path,
    kind: str,
) -> None:
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_always_pass(clock),
    )
    completed = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_check(*args: Any) -> Any:
        del args
        try:
            await asyncio.sleep(10)
            completed.set()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return True

    ports_kwargs: dict[str, Any]
    if kind == "profile":
        ports_kwargs = {"profile_check": blocked_check}
    else:
        ports_kwargs = {"capabilities_check": blocked_check}
    lock_path = _lock_path(tmp_path, f"precheck-{kind}.lock")
    started = time.monotonic()
    report = await run(
        task,
        RuntimePorts(
            scope=scope,
            driver=driver,
            registry=registry,
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=lock_path,
            sleep=_no_sleep,
            hard_wall_ns=120_000_000,
            **ports_kwargs,
        ),
        controller,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.4 + CI_DELAY_S, elapsed
    assert report.status == TerminalStatus.CANCELLED
    assert report.reason == "wall_limit_exceeded"
    assert driver.observe_count == 0
    assert driver.dispatch_count == 0
    assert completed.is_set() is False
    await asyncio.sleep(0)
    assert cancelled.is_set() is True
    _assert_lease_reacquirable(lock_path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_reason"),
    [
        ("timeout", TerminalStatus.BLOCKED, "predispatch_check_failed"),
        ("wall", TerminalStatus.CANCELLED, "wall_limit_exceeded"),
    ],
)
async def test_real_time_blocked_predispatch_check_is_bounded_with_zero_dispatch(
    tmp_path: Path,
    mode: str,
    expected_status: TerminalStatus,
    expected_reason: str,
) -> None:
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=_read_fail_first_pass(clock),
    )
    completed = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_predispatch(*args: Any) -> Any:
        del args
        try:
            await asyncio.sleep(10)
            completed.set()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return True

    lock_path = _lock_path(tmp_path, f"predispatch-{mode}.lock")
    journal = _journal(tmp_path, clock)
    with journal:
        started = time.monotonic()
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                predispatch_check=blocked_predispatch,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=lock_path,
                sleep=_no_sleep,
                approval_timeout_ns=60_000_000 if mode == "timeout" else 30_000_000_000,
                hard_wall_ns=90_000_000 if mode == "wall" else 600_000_000_000,
            ),
            controller,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 0.4 + CI_DELAY_S, elapsed
        assert report.status == expected_status, (report.reason, report.receipts)
        assert report.reason == expected_reason
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
        assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
    assert completed.is_set() is False
    await asyncio.sleep(0)
    assert cancelled.is_set() is True
    _assert_lease_reacquirable(lock_path)


@pytest.mark.asyncio
async def test_real_time_blocked_noop_verification_read_is_bounded_by_hard_wall(
    tmp_path: Path,
) -> None:
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    completed = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_read(driver_obj: _TestDriver, check: Check, index: int) -> Verdict:
        del driver_obj, check, index
        try:
            await asyncio.sleep(10)
            completed.set()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("blocked read should be cancelled")

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=blocked_read,
    )
    lock_path = _lock_path(tmp_path, "blocked-noop-read.lock")
    started = time.monotonic()
    report = await run(
        task,
        RuntimePorts(
            scope=scope,
            driver=driver,
            registry=registry,
            direct_step=_fill_step(),
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=lock_path,
            sleep=_no_sleep,
            hard_wall_ns=120_000_000,
        ),
        controller,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.4 + CI_DELAY_S, elapsed
    assert report.status == TerminalStatus.CANCELLED
    assert report.reason == "wall_limit_exceeded"
    assert driver.dispatch_count == 0
    assert completed.is_set() is False
    await asyncio.sleep(0)
    assert cancelled.is_set() is True
    _assert_lease_reacquirable(lock_path)


@pytest.mark.asyncio
async def test_real_time_blocked_post_dispatch_verification_read_keeps_ack_outstanding(
    tmp_path: Path,
) -> None:
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    cancelled = asyncio.Event()

    async def read(driver_obj: _TestDriver, check: Check, call_index: int) -> Verdict:
        del driver_obj
        if call_index <= 2:
            return Verdict(
                state=VerdictState.FAIL,
                check_id=expected_check_id(check),
                evidence_ref="ev:fail",
                observed_ns=clock.now_ns(),
            )
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return Verdict(
            state=VerdictState.PASS,
            check_id=expected_check_id(check),
            evidence_ref="ev:late",
            observed_ns=clock.now_ns(),
        )

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=read,
    )
    lock_path = _lock_path(tmp_path, "post-dispatch-read.lock")
    journal = _journal(tmp_path, clock)
    with journal:
        started = time.monotonic()
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=lock_path,
                sleep=_no_sleep,
                hard_wall_ns=200_000_000,
            ),
            controller,
        )
        elapsed = time.monotonic() - started
        assert elapsed < 0.4 + CI_DELAY_S, elapsed
        assert report.status == TerminalStatus.CANCELLED
        assert report.reason == "wall_limit_exceeded"
        assert driver.dispatch_count == 1
        assert len(report.receipts) == 1
        receipt = report.receipts[0]
        assert receipt.state == "ACK"
        assert report.outstanding_actions == (receipt.action_id,)
        assert receipt.state != "VERIFIED"
        durable = journal.list_receipts()
        assert len(durable) == 1
        assert durable[0].state == ActionState.ACK
        assert durable[0].id == receipt.action_id
    await asyncio.sleep(0)
    assert cancelled.is_set() is True
    _assert_lease_reacquirable(lock_path)


@pytest.mark.asyncio
async def test_real_time_wall_limit_seen_first_by_the_action_is_not_reported_as_a_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def late_watchdog(state: Any) -> None:
        await asyncio.sleep(10)

    monkeypatch.setattr("deskagent.runtime.controller._run_deadline_watchdog", late_watchdog)
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    async def dispatch(driver_obj: _TestDriver, intent: Intent) -> Result:
        del driver_obj, intent
        await asyncio.sleep(10)
        raise AssertionError("the wall limit ends the wait")

    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        dispatch_fn=dispatch,
    )
    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            _task(scope),
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path, "wall-first.lock"),
                sleep=_no_sleep,
                hard_wall_ns=300_000_000,
            ),
            controller,
        )
    assert len(driver.permits) == 1
    assert (report.status, report.reason) == (TerminalStatus.CANCELLED, "wall_limit_exceeded")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["observe", "planner", "read", "precheck"])
async def test_real_time_active_budget_timeout_blocks_and_releases_lease(
    tmp_path: Path,
    kind: str,
) -> None:
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    task = _task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    cancelled = asyncio.Event()
    planner: _BlockedPlanner | None = None

    async def blocked_noop(*args: Any) -> Any:
        del args
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return None

    async def blocked_observe(driver_obj: _TestDriver) -> None:
        del driver_obj
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def blocked_read(driver_obj: _TestDriver, check: Check, index: int) -> Verdict:
        del driver_obj, check, index
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("read should be cancelled")

    driver_kwargs: dict[str, Any] = {}
    if kind == "observe":
        driver_kwargs["observe_fn"] = blocked_observe
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        read_fn=blocked_read if kind == "read" else _read_fail_first_pass(clock),
        **driver_kwargs,
    )
    tracker = BudgetTracker(BudgetCaps(max_active_ns=60_000_000), mono_ns=clock.now_ns)
    ports_kwargs: dict[str, Any] = {}
    if kind == "planner":
        planner = _BlockedPlanner()
        ports_kwargs["planner"] = planner
    elif kind == "precheck":
        ports_kwargs["capabilities_check"] = blocked_noop
        ports_kwargs["direct_step"] = _fill_step()
    else:
        ports_kwargs["direct_step"] = _fill_step()
    lock_path = _lock_path(tmp_path, f"active-{kind}.lock")
    started = time.monotonic()
    report = await run(
        task,
        RuntimePorts(
            scope=scope,
            driver=driver,
            registry=registry,
            clock=clock,
            controller=controller,
            authority=authority,
            budget=tracker,
            lease_path=lock_path,
            sleep=_no_sleep,
            **ports_kwargs,
        ),
        controller,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.4 + CI_DELAY_S, elapsed
    assert report.status == TerminalStatus.BLOCKED
    assert report.reason == "budget_exhausted"
    assert driver.dispatch_count == 0
    await asyncio.sleep(0)
    if planner is not None:
        assert planner.completed.is_set() is False
        assert planner.cancelled.is_set() is True
    else:
        assert cancelled.is_set() is True
    _assert_lease_reacquirable(lock_path)


@pytest.mark.asyncio
async def test_real_time_approval_ignoring_cancel_is_bounded_and_detached_cleanly(
    tmp_path: Path,
) -> None:
    clock = _real_clock()
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    cancelled_seen = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()

    async def stubborn_approval(intent: Intent, decision: Any) -> Approval | None:
        del intent, decision
        try:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled_seen.set()
                await release.wait()
                return None
            return None
        finally:
            finished.set()

    lock_path = _lock_path(tmp_path, "stubborn-approval.lock")
    started = time.monotonic()
    report = await run(
        task,
        RuntimePorts(
            scope=scope,
            driver=driver,
            registry=registry,
            direct_step=_fill_step(),
            approval_provider=stubborn_approval,
            clock=clock,
            controller=controller,
            authority=authority,
            lease_path=lock_path,
            sleep=_no_sleep,
            approval_timeout_ns=40_000_000,
        ),
        controller,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 0.8 + CI_DELAY_S, elapsed
    assert report.status == TerminalStatus.BLOCKED
    assert report.reason == "approval_expired"
    assert driver.dispatch_count == 0
    assert cancelled_seen.is_set() is True
    assert finished.is_set() is False
    release.set()
    await asyncio.wait_for(finished.wait(), timeout=1.0)
    await asyncio.sleep(0)
    _assert_lease_reacquirable(lock_path)


# ---------------------------------------------------------------------------
# Follow-up regressions: real-time skill approval/confirmation timers
# ---------------------------------------------------------------------------


SkillProviderBuilder = Callable[[StopController, PermitAuthority], Callable[..., Any] | None]


async def _run_skill_real_time(
    fixture: _SkillParityFixture,
    *,
    lock_path: Path,
    clock: FakeClock | None = None,
    approval_builder: SkillProviderBuilder | None = None,
    confirmation_builder: SkillProviderBuilder | None = None,
    approval_timeout_ns: int = 30_000_000_000,
    hard_wall_ns: int = 600_000_000_000,
    budget_caps: BudgetCaps | None = None,
) -> tuple[Any, _TestDriver, float, StopController]:
    actual_clock = clock if clock is not None else _real_clock()
    controller = StopController(clock=actual_clock)
    authority = PermitAuthority(controller, clock=actual_clock)
    driver = _TestDriver(
        scope=fixture.scope,
        clock=actual_clock,
        controller=controller,
        authority=authority,
        registry=fixture.registry,
        lane=Lane.BROWSER,
        surface="orders",
        facts={"title": "Orders", "screen": "orders.list"},
        policy_profile=load_profile(REPO_ROOT / "profiles" / "orders.json"),
        read_fn=_read_fail_first_pass(actual_clock),
    )
    approval_provider = (
        approval_builder(controller, authority) if approval_builder is not None else None
    )
    confirmation_provider = (
        confirmation_builder(controller, authority) if confirmation_builder is not None else None
    )
    tracker = (
        BudgetTracker(budget_caps, mono_ns=actual_clock.now_ns) if budget_caps is not None else None
    )
    ports = RuntimePorts(
        scope=fixture.scope,
        driver=driver,
        registry=fixture.registry,
        knowledge=fixture.knowledge,
        skill_runtime=fixture.runtime,
        explicit_skill=fixture.command,
        approval_provider=approval_provider,
        confirmation_provider=confirmation_provider,
        budget=tracker,
        clock=actual_clock,
        controller=controller,
        authority=authority,
        lease_path=lock_path,
        sleep=_no_sleep,
        approval_timeout_ns=approval_timeout_ns,
        hard_wall_ns=hard_wall_ns,
    )
    started = time.monotonic()
    report = await run(fixture.task, ports, controller)
    elapsed = time.monotonic() - started
    return report, driver, elapsed, controller


def _confirmation_rule() -> Rule:
    return Rule.model_validate(
        {
            "id": "r-confirm",
            "revision": 1,
            "scope": "$scope",
            "source": "local_operator",
            "when": {"confirm_flag": True},
            "require": "confirm",
            "expires_utc": None,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_reason"),
    [
        ("expiry", TerminalStatus.BLOCKED, "approval_expired"),
        ("wall", TerminalStatus.CANCELLED, "wall_limit_exceeded"),
        ("stop", TerminalStatus.CANCELLED, "stop_latched"),
    ],
)
async def test_real_time_skill_approval_timers_are_bounded(
    tmp_path: Path,
    mode: str,
    expected_status: TerminalStatus,
    expected_reason: str,
) -> None:
    fixture = _skill_parity_fixture(tmp_path)
    lock_path = _lock_path(tmp_path, f"skill-approval-{mode}.lock")
    try:
        holder: dict[str, Any] = {}

        def build(controller: StopController, authority: PermitAuthority) -> Callable[..., Any]:
            del authority
            callback, completed, cancelled = _blocked_async_callback(
                None,
                controller=controller,
                trip=mode == "stop",
            )
            holder["completed"] = completed
            holder["cancelled"] = cancelled
            return callback

        report, driver, elapsed, _controller = await _run_skill_real_time(
            fixture,
            lock_path=lock_path,
            approval_builder=build,
            approval_timeout_ns=40_000_000 if mode == "expiry" else 30_000_000_000,
            hard_wall_ns=90_000_000 if mode == "wall" else 600_000_000_000,
        )
        assert elapsed < 0.3 + CI_DELAY_S, elapsed
        assert report.status == expected_status, (report.reason, report.receipts)
        assert report.reason == expected_reason
        assert driver.dispatch_count == 0
        assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
        assert holder["completed"].is_set() is False
        await asyncio.sleep(0)
        assert holder["cancelled"].is_set() is True
        _assert_lease_reacquirable(lock_path)
    finally:
        fixture.knowledge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_reason"),
    [
        ("expiry", TerminalStatus.BLOCKED, "confirmation_expired"),
        ("wall", TerminalStatus.CANCELLED, "wall_limit_exceeded"),
        ("stop", TerminalStatus.CANCELLED, "stop_latched"),
        ("success", TerminalStatus.VERIFIED, "task_verified"),
    ],
)
async def test_real_time_skill_confirmation_timers_and_success(
    tmp_path: Path,
    mode: str,
    expected_status: TerminalStatus,
    expected_reason: str,
) -> None:
    fixture = _skill_parity_fixture(
        tmp_path,
        rules=[_confirmation_rule()],
        trusted_facts={"confirm_flag": True},
    )
    lock_path = _lock_path(tmp_path, f"skill-confirm-{mode}.lock")
    try:
        holder: dict[str, Any] = {"confirm_calls": 0}

        async def confirm_success(*args: Any) -> bool:
            del args
            holder["confirm_calls"] += 1
            return True

        def success_confirmation_builder(
            _controller: StopController, _authority: PermitAuthority
        ) -> Callable[..., Any]:
            return confirm_success

        def blocked_confirmation_builder(
            controller: StopController, authority: PermitAuthority
        ) -> Callable[..., Any]:
            del authority
            callback, completed, cancelled = _blocked_async_callback(
                False,
                controller=controller,
                trip=mode == "stop",
            )
            holder["completed"] = completed
            holder["cancelled"] = cancelled
            return callback

        chosen_confirmation_builder: SkillProviderBuilder = (
            success_confirmation_builder if mode == "success" else blocked_confirmation_builder
        )
        report, driver, elapsed, _controller = await _run_skill_real_time(
            fixture,
            lock_path=lock_path,
            approval_builder=lambda _controller, authority: _approval_provider(authority),
            confirmation_builder=chosen_confirmation_builder,
            approval_timeout_ns=40_000_000 if mode == "expiry" else 30_000_000_000,
            hard_wall_ns=90_000_000 if mode == "wall" else 600_000_000_000,
        )
        if mode == "success":
            assert elapsed < 0.5 + CI_DELAY_S, elapsed
            assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
            assert report.reason == expected_reason
            assert driver.dispatch_count == 1
            assert holder["confirm_calls"] == 1
            assert any(receipt.state == "VERIFIED" for receipt in report.receipts)
        else:
            assert elapsed < 0.3 + CI_DELAY_S, elapsed
            assert report.status == expected_status, (report.reason, report.receipts)
            assert report.reason == expected_reason
            assert driver.dispatch_count == 0
            assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
            assert holder["completed"].is_set() is False
            await asyncio.sleep(0)
            assert holder["cancelled"].is_set() is True
        _assert_lease_reacquirable(lock_path)
    finally:
        fixture.knowledge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["approval", "confirmation"])
async def test_skill_approval_or_confirmation_pause_active_clock_with_fake_clock(
    tmp_path: Path,
    kind: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    caps = BudgetCaps(max_active_ns=1_000_000_000)
    is_approval = kind == "approval"
    fixture = _skill_parity_fixture(
        tmp_path,
        rules=() if is_approval else [_confirmation_rule()],
        trusted_facts={} if is_approval else {"confirm_flag": True},
    )
    lock_path = _lock_path(tmp_path, f"skill-pause-{kind}.lock")

    def build_approval(
        controller: StopController, authority: PermitAuthority
    ) -> Callable[..., Any]:
        del controller

        def approve(intent: Intent, decision: Any) -> Approval | None:
            prompt = begin_approval(intent, decision=decision, authority=authority)
            approval = TrustedLocalDisplay(authority).confirm(prompt, approved=True)
            clock.advance(10_000_000_000)
            return approval

        return approve

    async def confirm_after_wait(*args: Any) -> bool:
        del args
        clock.advance(10_000_000_000)
        return True

    try:
        report, driver, _elapsed, _controller = await _run_skill_real_time(
            fixture,
            lock_path=lock_path,
            clock=clock,
            approval_builder=build_approval,
            confirmation_builder=(
                None if is_approval else (lambda _controller, _authority: confirm_after_wait)
            ),
            budget_caps=caps,
            hard_wall_ns=20_000_000_000,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.active_ns < 1_000_000_000
        assert report.wall_ns >= 10_000_000_000
        assert driver.dispatch_count == 1
        _assert_lease_reacquirable(lock_path)
    finally:
        fixture.knowledge.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "expected_reason"),
    [
        ("approval", "approval_expired"),
        ("confirmation", "confirmation_expired"),
    ],
)
async def test_skill_approval_and_confirmation_shortened_expiry_with_fake_clock(
    tmp_path: Path,
    kind: str,
    expected_reason: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    is_approval = kind == "approval"
    fixture = _skill_parity_fixture(
        tmp_path,
        rules=() if is_approval else [_confirmation_rule()],
        trusted_facts={} if is_approval else {"confirm_flag": True},
    )
    lock_path = _lock_path(tmp_path, f"skill-short-expiry-{kind}.lock")
    try:
        if is_approval:

            def build_approval(
                controller: StopController, authority: PermitAuthority
            ) -> Callable[..., Any]:
                del controller

                def approve(intent: Intent, decision: Any) -> Approval | None:
                    prompt = begin_approval(intent, decision=decision, authority=authority)
                    approval = TrustedLocalDisplay(authority).confirm(prompt, approved=True)
                    clock.advance(20_000_000_000)
                    return approval

                return approve

            approval_builder: SkillProviderBuilder | None = build_approval
            confirmation_builder: SkillProviderBuilder | None = None
        else:

            async def confirm_after_wait(*args: Any) -> bool:
                del args
                clock.advance(20_000_000_000)
                return True

            def approval_builder(
                _controller: StopController, authority: PermitAuthority
            ) -> Callable[..., Any]:
                return _approval_provider(authority)

            def confirmation_builder(
                _controller: StopController, _authority: PermitAuthority
            ) -> Callable[..., Any]:
                return confirm_after_wait

        report, driver, _elapsed, _controller = await _run_skill_real_time(
            fixture,
            lock_path=lock_path,
            clock=clock,
            approval_builder=approval_builder,
            confirmation_builder=confirmation_builder,
            approval_timeout_ns=10_000_000_000,
            hard_wall_ns=20_000_000_000,
        )
        assert report.status == TerminalStatus.BLOCKED, (report.reason, report.receipts)
        assert report.reason == expected_reason
        assert driver.dispatch_count == 0
        assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
        _assert_lease_reacquirable(lock_path)
    finally:
        fixture.knowledge.close()


# ---------------------------------------------------------------------------
# Follow-up regressions: default lock path symlink safety
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform_name", "relative_parts"),
    [
        ("linux", (".local", "state", "deskagent")),
        ("darwin", ("Library", "Application Support", "DeskAgent")),
    ],
    ids=["linux", "darwin"],
)
def test_default_lock_path_refuses_symlink_root_without_touching_victim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform_name: str,
    relative_parts: tuple[str, ...],
) -> None:
    import pwd

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir(mode=0o700)
    os.chmod(fake_home, 0o700)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_dir=str(fake_home)),
    )
    monkeypatch.setattr(sys, "platform", platform_name)
    root = fake_home.joinpath(*relative_parts)
    root.parent.mkdir(parents=True, exist_ok=True)
    victim = tmp_path / "victim"
    victim.mkdir(mode=0o700)
    os.chmod(victim, 0o755)
    marker = victim / "marker.txt"
    marker.write_text("keep", encoding="utf-8")
    os.chmod(marker, 0o644)
    root.symlink_to(victim, target_is_directory=True)
    with pytest.raises(SessionLeaseError):
        lease_module.default_lock_path()
    assert stat.S_IMODE(victim.stat().st_mode) == 0o755
    assert marker.read_text(encoding="utf-8") == "keep"
    assert root.is_symlink() is True
    assert root.resolve() == victim.resolve()


def test_default_lock_path_normal_create_is_owner_only_and_lock_is_0600(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pwd

    fake_home = tmp_path / "fake-home"
    fake_home.mkdir(mode=0o700)
    os.chmod(fake_home, 0o700)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda uid: SimpleNamespace(pw_dir=str(fake_home)),
    )
    monkeypatch.setattr(sys, "platform", "linux")
    path = lease_module.default_lock_path()
    root = path.parent
    assert root == fake_home / ".local" / "state" / "deskagent"
    assert root.is_dir() and not root.is_symlink()
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    lease = acquire_session_lock(path, owner="normal")
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert lease.held is True
    finally:
        lease.release()


@pytest.mark.asyncio
async def test_planner_approval_wait_pauses_active_clock_with_fake_clock(
    tmp_path: Path,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope()
    registry = _registry()
    task = _commit_fill_task(scope)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _TestDriver(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
    )
    planner = _ScriptedPlanner([_fill_action(), _finish_proposal])
    caps = BudgetCaps(max_active_ns=1_000_000_000)

    def approve(intent: Intent, decision: Any) -> Approval | None:
        prompt = begin_approval(intent, decision=decision, authority=authority)
        approval = TrustedLocalDisplay(authority).confirm(prompt, approved=True)
        clock.advance(10_000_000_000)
        return approval

    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                planner=planner,
                approval_provider=approve,
                budget=BudgetTracker(caps, mono_ns=clock.now_ns),
                hard_wall_ns=20_000_000_000,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path, "planner-pause.lock"),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.active_ns < 1_000_000_000
        assert report.wall_ns >= 10_000_000_000
        assert driver.dispatch_count == 1


# ---------------------------------------------------------------------------
# Follow-up regressions: concrete driver-bound deadline for permitted pauses
# ---------------------------------------------------------------------------


def _install_toolkit_confirm_rule(env: _ToolkitEnv) -> None:
    knowledge = env.knowledge
    active = knowledge.active(env.scope, "workspace", "workspace.create_draft")
    assert active is not None and active.rules
    rule = active.rules[0].model_copy(
        update={
            "when": {"account_scope": env.scope.account},
            "require": "confirm",
        }
    )
    installed = knowledge.install_bundle(
        active.map,
        [rule],
        active.skill.model_copy(update={"version": 2}),
        scope=env.scope,
        operator=local_operator(),
        review_ref="test:toolkit-confirm-review",
        contract_registry=env.toolkit.registry,
    )
    knowledge.activate(installed.digest, scope=env.scope, operator=local_operator())


def _toolkit_spy(env: _ToolkitEnv) -> list[tuple[Intent, object]]:
    captured: list[tuple[Intent, object]] = []
    original = env.toolkit.dispatch

    async def spy(intent: Intent, permit: object) -> Result:
        captured.append((intent, permit))
        return await original(intent, permit)

    cast(Any, env.toolkit).dispatch = spy
    return captured


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_s", [1, 10])
async def test_real_toolkit_confirm_pause_extends_bound_intent_deadline_and_verifies_once(
    tmp_path: Path,
    wait_s: int,
) -> None:
    base = tmp_path / f"toolkit-wait-{wait_s}"
    clock = FakeClock(CLOCK_START)
    env = _toolkit_env(base, clock)
    lock_path = _lock_path(base, "toolkit.lock")
    try:
        _install_toolkit_confirm_rule(env)
        captured = _toolkit_spy(env)

        async def confirm_after_wait(*_args: Any) -> bool:
            clock.advance(wait_s * 1_000_000_000)
            return True

        report = await run(
            env.task,
            RuntimePorts(
                scope=env.scope,
                driver=env.toolkit,
                registry=env.toolkit.registry,
                journal=env.journal,
                knowledge=env.knowledge,
                skill_runtime=env.runtime,
                explicit_skill=env.command,
                confirmation_provider=confirm_after_wait,
                clock=clock,
                controller=env.controller,
                authority=env.authority,
                lease_path=lock_path,
                sleep=_no_sleep,
            ),
            env.controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.reason == "task_verified"
        assert len(captured) == 1
        dispatched, permit = captured[0]
        assert report.receipts and len(report.receipts) == 1
        receipt = report.receipts[0]
        assert receipt.action_id == dispatched.action_id
        assert receipt.state == "VERIFIED"
        assert dispatched.deadline_ns > clock.now_ns()
        assert dispatched.bindings == {
            "dest": "drafts/controller.txt",
            "body": "controller draft body\n",
        }
        assert getattr(permit, "consumed", False) is True
        durable = env.journal.list_receipts()
        assert len(durable) == 1
        assert durable[0].id == dispatched.action_id
        assert durable[0].state == ActionState.VERIFIED
        target = env.root / "drafts" / "controller.txt"
        assert target.read_text(encoding="utf-8") == "controller draft body\n"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert sorted(path.name for path in (env.root / "drafts").iterdir()) == ["controller.txt"]
        _assert_lease_reacquirable(lock_path)
    finally:
        await env.toolkit.close()
        env.knowledge.close()
        env.journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_reason"),
    [
        ("expiry", TerminalStatus.BLOCKED, "confirmation_expired"),
        ("stop", TerminalStatus.CANCELLED, "stop_latched"),
        ("revocation", TerminalStatus.BLOCKED, "grant_revoked"),
    ],
)
async def test_real_toolkit_late_expiry_stop_revocation_still_blocks_before_write(
    tmp_path: Path,
    mode: str,
    expected_status: TerminalStatus,
    expected_reason: str,
) -> None:
    base = tmp_path / f"toolkit-block-{mode}"
    clock = FakeClock(CLOCK_START)
    env = _toolkit_env(base, clock)
    lock_path = _lock_path(base, "toolkit.lock")
    try:
        _install_toolkit_confirm_rule(env)
        captured = _toolkit_spy(env)
        revoked = {"value": False}

        def grant_provider(*_args: Any) -> Grant:
            return Grant(profile="workspace.draft", revoked=revoked["value"])

        runtime = replace(env.runtime, grant_provider=grant_provider)

        async def confirmation(*_args: Any) -> bool:
            if mode == "expiry":
                clock.advance(10_000_000_000)
                return True
            if mode == "stop":
                env.controller.trip(StopReason.OPERATOR)
                return True
            revoked["value"] = True
            return True

        report = await run(
            env.task,
            RuntimePorts(
                scope=env.scope,
                driver=env.toolkit,
                registry=env.toolkit.registry,
                journal=env.journal,
                knowledge=env.knowledge,
                skill_runtime=runtime,
                explicit_skill=env.command,
                confirmation_provider=confirmation,
                approval_timeout_ns=(5_000_000_000 if mode == "expiry" else 30_000_000_000),
                clock=clock,
                controller=env.controller,
                authority=env.authority,
                lease_path=lock_path,
                sleep=_no_sleep,
            ),
            env.controller,
        )
        assert report.status == expected_status, (report.reason, report.receipts)
        assert report.reason == expected_reason
        assert captured == []
        assert env.journal.list_receipts() == []
        assert not (env.root / "drafts" / "controller.txt").exists()
        assert list((env.root / "drafts").iterdir()) == []
        assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
        _assert_lease_reacquirable(lock_path)
    finally:
        await env.toolkit.close()
        env.knowledge.close()
        env.journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["skill", "direct"])
async def test_real_toolkit_skill_and_direct_execution_capped_at_five_seconds_active(
    tmp_path: Path,
    route: str,
) -> None:
    base = tmp_path / f"toolkit-cap-{route}"
    clock = FakeClock(CLOCK_START)
    env = _toolkit_env(base, clock)
    lock_path = _lock_path(base, "toolkit.lock")
    try:
        calls = {"count": 0}

        async def over_cap(intent: Intent, permit: object) -> Result:
            del intent, permit
            calls["count"] += 1
            # Simulate a concrete driver consuming more than the 5 s active cap
            # without ever reaching the real write; the controller must fence.
            clock.advance(6_000_000_000)
            await env.controller.wait_stopped()
            raise StopRequested("stopped_after_active_cap")

        cast(Any, env.toolkit).dispatch = over_cap
        ports = RuntimePorts(
            scope=env.scope,
            driver=env.toolkit,
            registry=env.toolkit.registry,
            journal=env.journal,
            knowledge=env.knowledge,
            skill_runtime=env.runtime,
            clock=clock,
            controller=env.controller,
            authority=env.authority,
            lease_path=lock_path,
            sleep=_no_sleep,
        )
        if route == "skill":
            ports.explicit_skill = env.command
        else:
            ports.direct_step = Step(
                op=StepOp.INVOKE,
                target="workspace.create_draft",
                args=[
                    StepArg(name="dest", slot="dest"),
                    StepArg(name="body", slot="body"),
                ],
                x=None,
                y=None,
            )
        report = await run(env.task, ports, env.controller)
        assert report.status == TerminalStatus.CANCELLED, (report.reason, report.receipts)
        assert calls["count"] == 1
        assert not (env.root / "drafts" / "controller.txt").exists()
        assert all(receipt.state != "VERIFIED" for receipt in report.receipts)
        durable = env.journal.list_receipts()
        assert all(receipt.state != ActionState.VERIFIED for receipt in durable)
        _assert_lease_reacquirable(lock_path)
    finally:
        await env.toolkit.close()
        env.knowledge.close()
        env.journal.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("driver_kind", ["browser", "desktop"])
async def test_concrete_browser_and_desktop_driver_pause_extends_bound_deadline_and_rechecks(
    tmp_path: Path,
    driver_kind: str,
) -> None:
    clock = FakeClock(CLOCK_START)
    scope = _scope(origins=("http://127.0.0.1:18765",))
    registry = _registry()
    is_desktop = driver_kind == "desktop"
    task = _task(scope, profile="desktop" if is_desktop else "base")
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    policy_profile = load_profile(
        REPO_ROOT / "profiles" / ("desktop.json" if is_desktop else "base.json")
    )
    operation_id = "desktop.search" if is_desktop else "browser.fill"

    def surface_fn(
        driver: _TestDriver,
        observation: Observation,
        surface_scope: Scope,
        intent: Intent,
        surface_task: Task,
    ) -> Surface:
        del driver, surface_task
        return _make_surface(
            scope=surface_scope,
            observation=observation,
            intent=intent,
            task=task,
            controller=controller,
            authority=authority,
            profile=policy_profile,
            watchdog=(
                WatchdogHealth.physical_ready(mode="native")
                if is_desktop
                else WatchdogHealth.managed_ready()
            ),
            physical=is_desktop,
            slot_bindings={"value": "value"},
            operation=OperationSpec(
                id=operation_id,
                effect=Effect.COMMIT,
                reversible=False,
                known_effect=True,
                role="textbox",
            ),
        )

    driver_cls = _MacStyleDriver if is_desktop else _ConcreteTestDriver
    driver = driver_cls(
        scope,
        clock,
        controller=controller,
        authority=authority,
        registry=registry,
        lane=Lane.DESKTOP if is_desktop else Lane.BROWSER,
        surface="desktop" if is_desktop else "page",
        policy_profile=policy_profile,
        effects={StepOp.FILL: Effect.COMMIT},
        read_fn=_read_fail_first_pass(clock),
        surface_fn=surface_fn,
    )

    def approve(intent: Intent, decision: Any) -> Approval | None:
        prompt = begin_approval(intent, decision=decision, authority=authority)
        approval = TrustedLocalDisplay(authority).confirm(prompt, approved=True)
        clock.advance(10_000_000_000)
        return approval

    journal = _journal(tmp_path, clock)
    with journal:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=registry,
                journal=journal,
                direct_step=_fill_step(),
                approval_provider=approve,
                budget=BudgetTracker(BudgetCaps(max_active_ns=1_000_000_000), mono_ns=clock.now_ns),
                hard_wall_ns=20_000_000_000,
                clock=clock,
                controller=controller,
                authority=authority,
                lease_path=_lock_path(tmp_path, f"{driver_kind}-pause.lock"),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.active_ns < 1_000_000_000
        assert report.wall_ns >= 10_000_000_000
        assert driver.dispatch_count == 1
        assert driver.permits_consumed_at_dispatch == [True]
        assert driver.intents[0].deadline_ns > clock.now_ns()
        assert _journal_states(journal) == ["VERIFIED"]
    _assert_lease_reacquirable(_lock_path(tmp_path, f"{driver_kind}-pause.lock"))


@pytest.mark.asyncio
async def test_unknown_readback_never_marks_draft_or_unproven_read_verified(
    tmp_path: Path,
) -> None:
    """Regression: OK draft (even with ref) or read without driver evidence stays failed."""
    for label, action, effects, driver_ref in (
        (
            "draft",
            _fill_action("n1", "value"),
            {StepOp.FILL: Effect.DRAFT},
            "driver:evidence:draft",
        ),
        (
            "read-no-evidence",
            _click_action("n2"),
            {StepOp.CLICK: Effect.READ},
            None,
        ),
    ):
        clock = FakeClock(CLOCK_START)
        scope = _scope()
        registry = _registry()
        task = _task(scope, allow=("inspect", "fill", "click", "invoke", "run_skill"))
        controller = StopController(clock=clock)
        authority = PermitAuthority(controller, clock=clock)

        def read_unknown(
            driver: _TestDriver,
            check: Check,
            call_index: int,
            *,
            _clock: FakeClock = clock,
        ) -> Verdict:
            del driver, call_index
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=expected_check_id(check),
                evidence_ref=None,
                observed_ns=_clock.now_ns(),
            )

        def dispatch_ok(
            driver: _TestDriver,
            intent: Intent,
            *,
            _driver_ref: str | None = driver_ref,
        ) -> Result:
            del driver
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.OK,
                code=ErrorCode.OK,
                effect=(
                    ResultEffect.CONFIRMED if intent.effect == Effect.DRAFT else ResultEffect.NONE
                ),
                evidence_ref=_driver_ref,
            )

        driver = _TestDriver(
            scope,
            clock,
            controller=controller,
            authority=authority,
            registry=registry,
            read_fn=read_unknown,
            dispatch_fn=dispatch_ok,
            effects=effects,
        )
        planner = _ScriptedPlanner(default=action)
        case_dir = tmp_path / label
        case_dir.mkdir(parents=True, exist_ok=True)
        journal = _journal(case_dir, clock)
        with journal:
            report = await run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=registry,
                    journal=journal,
                    planner=planner,
                    clock=clock,
                    controller=controller,
                    authority=authority,
                    lease_path=_lock_path(tmp_path, f"{label}-session.lock"),
                    sleep=_no_sleep,
                ),
                controller,
            )
            states = _journal_states(journal)
        assert report.status != TerminalStatus.VERIFIED, (label, report.status, report.reason)
        assert driver.dispatch_count >= 1, (
            label,
            report.status,
            report.reason,
            driver.calls,
            states,
        )
        assert "VERIFIED" not in states, (label, states, report.reason)
        assert report.receipts and all(receipt.state == "FAILED" for receipt in report.receipts), (
            label,
            report.status,
            report.reason,
            states,
        )


class _CU15OrdersDriver:
    """Minimal orders.search driver whose second control changes after step 0."""

    def __init__(self, scope: Scope, clock: FakeClock, *, controller: StopController) -> None:
        from deskagent.contracts.ports import RegisteredSpec
        from deskagent.safety import WatchdogHealth
        from deskagent.safety.policy import load_profile
        from deskagent.safety.scope import Surface, TargetSpec

        self._scope = scope
        self._clock = clock
        self._controller = controller
        self._authority = PermitAuthority(controller, clock=clock)
        self.authority = self._authority
        self.controller = controller
        self.run_id = new_uuid4()
        self.revision = 1
        self.drifted = False
        self.results_loaded = False
        self.filter_dispatches = 0
        self.search_dispatches = 0
        self.sent: list[Intent] = []
        self._last_obs: Observation | None = None
        self._policy = load_profile(Path("profiles/orders.json"))
        self._TargetSpec = TargetSpec
        self._Surface = Surface
        self._WatchdogHealth = WatchdogHealth
        self.registry = FakeRegistry()
        self.registry.register_reader(
            "orders_reader", fields=("selected", "record_id", "tenant", "confirmed")
        )
        self.registry.register_reader(
            "orders_search_reader", fields=("query", "result_ids", "result_id")
        )
        self.registry.register_skill("orders.search")
        self._RegisteredSpec = RegisteredSpec

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del scope, deadline
        search_label = "Find" if self.drifted else "Search"
        obs = Observation(
            v=1,
            id=new_uuid4(),
            run_id=self.run_id,
            lane=Lane.BROWSER,
            scope_id=self._scope.id,
            surface="orders.list",
            revision=self.revision,
            observed_ns=self._clock.now_ns(),
            frame_id=None,
            nodes=[
                Node(
                    ref=f"q{self.revision}",
                    role="textbox",
                    label="Search orders",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["fill", "press"],
                ),
                Node(
                    ref=f"s{self.revision}",
                    role="button",
                    label=search_label,
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                ),
            ],
            facts={"query_ready": True, "screen": "orders.list"},
        )
        self._last_obs = obs
        return obs

    def policy_surface(self, obs: Observation, scope: Scope, intent: Intent, task: Task) -> Any:
        from deskagent.safety.scope import OperationSpec

        del scope, task
        targets = {
            node.ref: self._TargetSpec(
                ref=node.ref,
                role=node.role,
                label=node.label,
                display_target=node.label,
                visible=node.visible,
                enabled=node.enabled,
                field_kind="search" if node.role == "textbox" else None,
                effect=Effect.DRAFT if node.role == "textbox" else Effect.READ,
                click_effect=Effect.READ if node.role == "button" else None,
                reversible=node.role == "textbox",
                tags=frozenset({"search", "reversible_draft"})
                if node.role == "textbox"
                else frozenset({"search", "read_only"}),
            )
            for node in obs.nodes
        }
        is_fill = intent.op == StepOp.FILL
        op_spec = OperationSpec(
            id=f"browser.{intent.op.value}",
            effect=Effect.DRAFT if is_fill else Effect.READ,
            reversible=is_fill,
            known_effect=True,
        )
        return self._Surface(
            scope=self._scope,
            account=self._scope.account,
            lane=Lane.BROWSER,
            surface=obs.surface,
            profile=self._policy,
            profile_path=Path("profiles/orders.json"),
            targets=targets,
            operation=op_spec,
            operations={intent.target: op_spec},
            origin=self._scope.origins[0],
            controller=self._controller,
            authority=self._authority,
            watchdog=self._WatchdogHealth(
                healthy=True,
                mode="managed",
                interception_reliable=True,
                device_hotplug_ok=True,
                input_origin_known=True,
                foreground_terminal=True,
                sigint_handler=True,
                local_stop_command=True,
            ),
            attended=True,
        )

    def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        return resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=self._controller.epoch,
            action_id=new_uuid4(),
            deadline_ns=self._clock.now_ns() + task.deadline_ms * 1_000_000,
            effect=Effect.DRAFT if step.op == StepOp.FILL else Effect.READ,
        )

    async def dispatch(self, intent: Intent, permit: Any) -> Result:
        del permit
        self.sent.append(intent)
        if intent.op == StepOp.FILL:
            self.filter_dispatches += 1
            self.drifted = True
            self.revision += 1
        elif intent.op == StepOp.CLICK:
            self.search_dispatches += 1
            self.results_loaded = True
            self.revision += 1
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.NONE,
            evidence_ref="ev:ok",
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        check_id = f"{check.reader}.{check.field}"
        state = VerdictState.PASS if self.results_loaded else VerdictState.FAIL
        return Verdict(
            state=state,
            check_id=check_id,
            evidence_ref="ev:read",
            observed_ns=self._clock.now_ns(),
        )

    async def close(self) -> None:
        return None


def _cu15_orders_setup(
    tmp_path: Path, query: str
) -> tuple[Scope, Task, KnowledgeRegistry, Any, SkillRuntimeContext]:
    from deskagent.knowledge import Grant, KnowledgeRegistry, local_operator

    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="tenant-orders-cu15",
        roots=[],
        origins=["http://127.0.0.1:43115"],
        windows=[],
        policy_rev=1,
    )
    reg = _CU15OrdersDriver(scope, FakeClock(CLOCK_START), controller=StopController()).registry
    knowledge = KnowledgeRegistry(
        tmp_path / "knowledge",
        clock=lambda: datetime.datetime(2026, 4, 21, 12, 0, tzinfo=datetime.UTC),
    )
    bundle = knowledge.install_builtin(
        "orders.search",
        scope=scope,
        operator=local_operator(),
        activate=True,
        contract_registry=reg,
    )
    task = Task(
        v=1,
        id=new_uuid4(),
        profile="orders.search",
        goal="Search orders for the query",
        scope_id=scope.id,
        slots={
            "query": Slot(kind=SlotKind.TEXT, value=query, origin=SlotOrigin.USER),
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
        allow=["orders.search", "orders.select"],
        deadline_ms=15_000,
    )
    runtime = SkillRuntimeContext(
        scope=scope,
        profile_version="orders.search@1",
        locale="en-US",
        origin=scope.origins[0],
        grant=Grant(profile="orders.search", account_scope=scope.account),
        now_utc=lambda: datetime.datetime(2026, 4, 21, 12, 0, tzinfo=datetime.UTC),
    )
    return scope, task, knowledge, bundle, runtime


@pytest.mark.asyncio
async def test_cu15_planner_route_drift_replans_only_remaining_step_and_blocks_repeat(
    tmp_path: Path,
) -> None:
    from deskagent.knowledge import BundleStatus, RemainingGoal
    from deskagent.planner.context import build_user_blocks

    canary = "CU15_PLANNER_CANARY_424242"
    scope, task, knowledge, bundle, runtime = _cu15_orders_setup(tmp_path, canary)
    clock = FakeClock(CLOCK_START)
    controller = StopController(clock=clock)
    driver = _CU15OrdersDriver(scope, clock, controller=controller)
    seen_contexts: list[PlannerContext] = []

    class _CU15Planner:
        async def decide(self, context: PlannerContext, deadline_ns: int) -> Proposal:
            del deadline_ns
            seen_contexts.append(context)
            turn = len(seen_contexts)
            if turn == 1:
                assert "orders.search" in context.skill_ids
                assert context.remaining_goal is None
                return Proposal(
                    v=1,
                    observation=context.safe_observation.id,
                    mode=Mode.SKILL,
                    steps=[
                        Step(op=StepOp.RUN_SKILL, target="orders.search", args=[], x=None, y=None)
                    ],
                    message=None,
                )
            if turn == 2:
                rg = context.remaining_goal
                assert isinstance(rg, RemainingGoal)
                assert rg.digest == bundle.digest
                assert rg.next_step_index == 1
                assert rg.reason == "missing_anchor"
                assert [(v.step_index, v.check_id) for v in rg.verified_steps] == [
                    (0, "filter_matches")
                ]
                assert [
                    (r.step_index, r.op, r.anchor_id, r.check_id) for r in rg.remaining_steps
                ] == [(1, "click", "search", "results_loaded")]
                # Disabled skill digest must not be offered again in this run.
                assert "orders.search" not in context.skill_ids
                # Canary never appears in remaining_goal payload.
                built = build_user_blocks(context)
                rg_json = json.dumps(built.trusted_payload["remaining_goal"], sort_keys=True)
                assert canary not in rg_json
                assert "Search orders" not in rg_json
                assert "127.0.0.1" not in rg_json
                # Attempt to repeat step 0 (fill filter) with the freshly issued ref!
                textbox = next(n for n in context.safe_observation.nodes if n.role == "textbox")
                return Proposal(
                    v=1,
                    observation=context.safe_observation.id,
                    mode=Mode.ACT,
                    steps=[
                        Step(
                            op=StepOp.FILL,
                            target=textbox.ref,
                            args=[StepArg(name="value", slot="query")],
                            x=None,
                            y=None,
                        )
                    ],
                    message=None,
                )
            if turn == 3:
                assert context.previous_failure is not None
                assert context.previous_failure.reason == "duplicate_verified_effect"
                assert "orders.search" not in context.skill_ids
                button = next(n for n in context.safe_observation.nodes if n.role == "button")
                return Proposal(
                    v=1,
                    observation=context.safe_observation.id,
                    mode=Mode.ACT,
                    steps=[Step(op=StepOp.CLICK, target=button.ref, args=[], x=None, y=None)],
                    message=None,
                )
            return Proposal(
                v=1,
                observation=context.safe_observation.id,
                mode=Mode.FINISH,
                steps=[],
                message=None,
            )

    try:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=driver.registry,
                planner=_CU15Planner(),
                knowledge=knowledge,
                skill_runtime=runtime,
                surface_provider=lambda intent, obs, task: driver.policy_surface(
                    obs, scope, intent, task
                ),
                profile_check=lambda t: t.profile == "orders.search",
                clock=clock,
                controller=controller,
                authority=driver.authority,
                lease_path=_lock_path(tmp_path, "cu15-planner.lock"),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.status, report.reason)
        assert driver.filter_dispatches == 1, "first verified write must not be repeated"
        assert driver.search_dispatches == 1
        assert len(seen_contexts) == 4
        assert knowledge.status(bundle.digest, scope) == BundleStatus.DISABLED
    finally:
        knowledge.close()


@pytest.mark.asyncio
async def test_cu15_explicit_local_route_drift_no_planner_carries_remaining_goal(
    tmp_path: Path,
) -> None:
    from deskagent.knowledge import BundleStatus, ExplicitSkillCommand, RemainingGoal

    canary = "CU15_LOCAL_CANARY_888888"
    scope, task, knowledge, bundle, runtime = _cu15_orders_setup(tmp_path, canary)
    clock = FakeClock(CLOCK_START)
    controller = StopController(clock=clock)
    driver = _CU15OrdersDriver(scope, clock, controller=controller)
    planner = _ScriptedPlanner()

    try:
        report = await run(
            task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=driver.registry,
                planner=planner,
                knowledge=knowledge,
                skill_runtime=runtime,
                explicit_skill=ExplicitSkillCommand(
                    task_id=task.id, scope_id=scope.id, skill_name="orders.search"
                ),
                surface_provider=lambda intent, obs, task: driver.policy_surface(
                    obs, scope, intent, task
                ),
                profile_check=lambda t: t.profile == "orders.search",
                clock=clock,
                controller=controller,
                authority=driver.authority,
                lease_path=_lock_path(tmp_path, "cu15-local.lock"),
                sleep=_no_sleep,
            ),
            controller,
        )
        assert report.status == TerminalStatus.BLOCKED
        assert report.reason == "missing_precondition"
        assert report.planner_calls == 0
        assert planner.calls == 0
        assert driver.filter_dispatches == 1
        assert driver.search_dispatches == 0
        assert isinstance(report.remaining_goal, RemainingGoal)
        assert report.remaining_goal.next_step_index == 1
        assert report.remaining_goal.reason == "missing_anchor"
        assert canary not in json.dumps(report.remaining_goal.to_dict(), sort_keys=True)
        assert knowledge.status(bundle.digest, scope) == BundleStatus.DISABLED
    finally:
        knowledge.close()


def test_cu15_repeat_guard_compares_controls_not_reissued_refs() -> None:
    from types import SimpleNamespace

    from deskagent.runtime.controller import _repeats_verified_effect, _VerifiedEffect

    def repeats(effect: _VerifiedEffect, ref: str, label: str) -> bool:
        nodes = [SimpleNamespace(ref=ref, role="textbox", label=label)]
        args = [StepArg(name="value", slot="query")]
        step = Step(op=StepOp.FILL, target=ref, args=args, x=None, y=None)
        return _repeats_verified_effect(
            cast(Any, SimpleNamespace(verified_effects=[effect])),
            step,
            cast(Any, SimpleNamespace(nodes=nodes)),
        )

    named = _VerifiedEffect(op="fill", target="n3", role="textbox", label="Filter")
    assert repeats(named, "n4", "Filter") is True
    assert repeats(named, "n3", "Notes") is False
    unnamed = _VerifiedEffect(op="fill", target="n3", role="textbox", label="")
    assert repeats(unnamed, "n3", "") is True
    assert repeats(unnamed, "n4", "") is False
