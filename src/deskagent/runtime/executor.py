"""Single-step and batch executor with local guards, permits and verification.

Concrete drivers own permit consumption when they expose ``policy_surface``
and a matching ``StopController``/``PermitAuthority`` (browser, toolkit, CUA);
the executor consumes exactly once for simple/fake drivers through ticket-03
``consumable`` authority and never consumes twice.  Toolkit-owned journals are
left to the Toolkit; otherwise this executor persists PREPARED -> ISSUING ->
ACK/UNCERTAIN -> VERIFIED/FAILED/BLOCKED through the ticket-04 Journal.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import threading
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, cast

from ..contracts.actions import (
    Effect,
    Intent,
    Result,
    ResultEffect,
    ResultStatus,
    Step,
    StepOp,
    validate_step_context,
)
from ..contracts.errors import (
    ContractError,
    DeskAgentError,
    ErrorCode,
    StopRequested,
)
from ..contracts.ports import Clock, Driver, Registry
from ..contracts.types import (
    Check,
    Frame,
    Lane,
    Observation,
    Scope,
    Task,
    Verdict,
    is_resource_ref,
)
from ..safety import (
    Approval,
    ApprovalError,
    PermitAuthority,
    PermitError,
    PolicyDenied,
    SafetyError,
    authorize,
    consume,
)
from ..safety.policy import load_profile
from ..safety.scope import (
    OperationSpec,
    Surface,
    TargetSpec,
    decision_operation_bytes,
)
from ..safety.stop import StopController, StopReason, WatchdogHealth
from ..state import JournalError
from ..state.budget import BudgetExceeded, BudgetTracker
from ..state.metrics import Stage, TimingRecorder
from ..state.receipts import (
    ActionState,
    ConflictingUnresolvedWrite,
    Journal,
)
from .recover import parse_reconcile_proof
from .verify import (
    DEFAULT_EVENT_KINDS,
    FRESH_READ_NS,
    NAVIGATION_WAIT_NS,
    STALE_OBSERVATION_NS,
    VERIFY_WAIT_NS,
    BoundedEventBus,
    DeadlineExceeded,
    VerificationResult,
    defer_call,
    is_image_only_check,
    run_bounded,
    validate_verdict,
    verify_checks,
)

__all__ = [
    "BudgetGuard",
    "DispatchOutcome",
    "ExecutionTemplate",
    "Executor",
    "Receipt",
    "RunWallLimitExceeded",
    "StepCancelled",
    "StepRefused",
    "execute_one",
]


class WallLimitExceeded(DeskAgentError):
    code = ErrorCode.TIMEOUT


class RunWallLimitExceeded(WallLimitExceeded):
    """The hard per-run wall limit elapsed."""


class StepRefused(Exception):
    """A local guard refused a step before external dispatch."""

    def __init__(
        self,
        reason: str,
        *,
        code: ErrorCode = ErrorCode.REFUSAL,
        detail: str = "",
        requires_review: bool = False,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.code = code
        self.detail = detail
        self.requires_review = requires_review


class StepCancelled(Exception):
    """A step was interrupted by stop or task cancellation."""

    def __init__(
        self,
        reason: str = "stop_latched",
        *,
        post_dispatch: bool = False,
        receipt: Receipt | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.post_dispatch = post_dispatch
        self.receipt = receipt


@dataclass(frozen=True)
class ExecutionTemplate:
    """One planner/direct/skill template to execute and verify."""

    step: Step
    before_checks: tuple[Check, ...] = ()
    after_checks: tuple[Check, ...] = ()
    effect: Effect | None = None
    timeout_ms: int = 5000
    step_index: int = 0
    navigation: bool = False
    capability: str | None = None

    def __post_init__(self) -> None:
        if type(self.timeout_ms) is not int or self.timeout_ms <= 0:
            raise ValueError("timeout_ms must be a positive integer")


@dataclass(frozen=True)
class Receipt:
    """Local execution receipt with safe refs only (mirrors journal summary)."""

    action_id: str
    run_id: str
    seq: int
    step_index: int
    op: str
    lane: str
    target_ref: str
    state: str
    result_status: str | None = None
    result_code: str | None = None
    effect: str = "none"
    evidence_ref: str | None = None
    intent_digest: str | None = None
    journal_receipt_id: str | None = None
    check_ref: str | None = None
    started_ns: int = 0
    ended_ns: int | None = None

    @property
    def unresolved(self) -> bool:
        return self.state in {"ISSUING", "ACK", "UNCERTAIN", "BLOCKED"}

    @property
    def terminal(self) -> bool:
        return self.state in {"VERIFIED", "FAILED"}

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "run_id": self.run_id,
            "seq": self.seq,
            "step_index": self.step_index,
            "op": self.op,
            "lane": self.lane,
            "target_ref": self.target_ref,
            "state": self.state,
            "result_status": self.result_status,
            "result_code": self.result_code,
            "effect": self.effect,
            "evidence_ref": self.evidence_ref,
            "intent_digest": self.intent_digest,
            "journal_receipt_id": self.journal_receipt_id,
            "check_ref": self.check_ref,
            "started_ns": self.started_ns,
            "ended_ns": self.ended_ns,
        }


@dataclass(frozen=True)
class DispatchOutcome:
    """Outcome of dispatching and finalising one prepared step."""

    receipt: Receipt
    result: Result | None
    cancelled: bool = False
    uncertain: bool = False
    needs_review: bool = False
    reason: str = "ok"
    verification: VerificationResult | None = None
    evidence_ref: str | None = None
    error_code: str | None = None


class BudgetGuard:
    """Shared per-run cap guard (active clock pauses during approval waits)."""

    def __init__(
        self,
        *,
        clock: Clock,
        tracker: BudgetTracker,
        run_id: str,
        active_budget_ns: int,
        wall_budget_ns: int,
    ) -> None:
        self.clock = clock
        self.tracker = tracker
        self.run_id = run_id
        self.active_budget_ns = max(0, active_budget_ns)
        self.wall_budget_ns = max(0, wall_budget_ns)
        self.start_wall_ns = clock.now_ns()
        self.active_elapsed_ns = 0
        self._last_active_mark_ns = self.start_wall_ns
        self._paused = False
        self._paused_at_ns: int | None = None
        self.approval_wait_ns = 0
        self._lock = threading.RLock()

    def now_ns(self) -> int:
        value = self.clock.now_ns()
        if type(value) is not int or value < 0:
            raise ContractError("monotonic clock returned invalid nanoseconds")
        return value

    @property
    def wall_deadline_ns(self) -> int:
        return self.start_wall_ns + self.wall_budget_ns

    @property
    def active_deadline_ns(self) -> int:
        return self.start_wall_ns + self.active_budget_ns

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def wall_elapsed_ns(self) -> int:
        return max(0, self.now_ns() - self.start_wall_ns)

    def remaining_active_ns(self) -> int:
        with self._lock:
            remaining = self.active_budget_ns - self.active_elapsed_ns
            if not self._paused:
                remaining -= max(0, self.now_ns() - self._last_active_mark_ns)
            return max(0, remaining)

    def remaining_wall_ns(self) -> int:
        return max(0, self.wall_deadline_ns - self.now_ns())

    def tick_active(self) -> None:
        with self._lock:
            now = self.now_ns()
            if self._paused:
                return
            delta = max(0, now - self._last_active_mark_ns)
            self._last_active_mark_ns = now
            if delta == 0:
                return
            if self.active_elapsed_ns + delta > self.active_budget_ns:
                raise BudgetExceeded("task active-time budget exhausted")
            self.tracker.record_activity(self.run_id, active_ns=delta)
            self.active_elapsed_ns += delta

    def check_wall(self, controller: StopController, epoch: int | None = None) -> None:
        controller.require_active(epoch)
        now = self.now_ns()
        if now > self.wall_deadline_ns:
            raise RunWallLimitExceeded("hard wall limit elapsed")
        with self._lock:
            elapsed = self.active_elapsed_ns
            if not self._paused:
                elapsed += max(0, now - self._last_active_mark_ns)
            if elapsed > self.active_budget_ns:
                raise BudgetExceeded("task active-time budget exhausted")

    def pause_active(self) -> int:
        with self._lock:
            self.tick_active()
            self._paused = True
            self._paused_at_ns = self.now_ns()
            return self._paused_at_ns

    def resume_active(self) -> int:
        with self._lock:
            now = self.now_ns()
            if self._paused_at_ns is not None:
                self.approval_wait_ns += max(0, now - self._paused_at_ns)
            self._paused = False
            self._paused_at_ns = None
            self._last_active_mark_ns = now
            return now

    def ensure_primitives(self, count: int = 1) -> None:
        snapshot = self.tracker.snapshot(self.run_id)
        if snapshot.primitives_remaining < count:
            raise BudgetExceeded("primitive budget exhausted")

    def consume_primitive(self, controller: StopController, count: int = 1) -> None:
        self.check_wall(controller)
        self.ensure_primitives(count)
        self.ticker_activity_primitive(count)

    def ticker_activity_primitive(self, count: int) -> None:
        with self._lock:
            self.tick_active()
            self.tracker.record_activity(self.run_id, primitives=count)

    def ensure_provider_request(self) -> None:
        snapshot = self.tracker.snapshot(self.run_id)
        if snapshot.requests_remaining < 1:
            raise BudgetExceeded("provider request budget exhausted")

    def record_external_request(self) -> None:
        request_id = f"runtime-{uuid.uuid4()}"
        self.tracker.commit_usage(self.run_id, request_id, 0, requests=1)


def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return value
    return value


async def _awaited(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _as_coro(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _call_sync_or_async(function: Callable[..., Any], *args: Any) -> Any:
    if inspect.iscoroutinefunction(function):
        return await function(*args)
    result = await asyncio.to_thread(function, *args)
    return await _awaited(result)


async def wait_issued_dispatch(
    dispatch_task: asyncio.Task[Any],
    *,
    controller: StopController,
    clock: Clock,
    deadline_ns: int | None = None,
    deadline_reason: str = "deadline_elapsed",
    grace_s: float = 1.0,
    poll_s: float = 0.01,
) -> tuple[Any, BaseException | None, bool, str | None]:
    """Wait for an already-issued driver operation without replaying it.

    Stop, external cancellation or the operation deadline trips the stop fence
    immediately, then waits a bounded grace period for the driver task to
    return its result/cleanup before cancelling it. Returns
    ``(value, error, interrupted, deadline_expired_reason)``.
    """
    loop = asyncio.get_running_loop()
    cancelled = False
    expired_reason: str | None = None
    stop_task: asyncio.Task[Any] | None = None
    grace_deadline: float | None = None
    if controller.stopped:
        cancelled = True
        grace_deadline = loop.time() + grace_s
    else:
        stop_task = asyncio.create_task(controller.wait_stopped())
    try:
        while not dispatch_task.done():
            if grace_deadline is not None and loop.time() >= grace_deadline:
                dispatch_task.cancel()
                with contextlib.suppress(BaseException):
                    await asyncio.wait_for(asyncio.shield(dispatch_task), timeout=0.25)
                if not dispatch_task.done():
                    dispatch_task.add_done_callback(
                        lambda done: done.exception() if not done.cancelled() else None
                    )
                cancelled = True
                break
            if grace_deadline is None and deadline_ns is not None:
                now = clock.now_ns()
                if now > deadline_ns:
                    expired_reason = deadline_reason
                    cancelled = True
                    with contextlib.suppress(Exception):
                        controller.trip(StopReason.OTHER)
                    if stop_task is not None:
                        if not stop_task.done():
                            stop_task.cancel()
                        with contextlib.suppress(BaseException):
                            await stop_task
                        stop_task = None
                    grace_deadline = loop.time() + grace_s
                    continue
            waiters: set[asyncio.Task[Any]] = {dispatch_task}
            if stop_task is not None and not stop_task.done():
                waiters.add(stop_task)
            if grace_deadline is not None:
                timeout: float | None = max(0.0, grace_deadline - loop.time())
            elif deadline_ns is not None:
                remaining_s = max(0.0005, (deadline_ns - clock.now_ns()) / 1_000_000_000.0)
                timeout = min(poll_s, remaining_s)
            else:
                timeout = None
            try:
                done, _pending = await asyncio.wait(
                    waiters,
                    timeout=timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError:
                cancelled = True
                with contextlib.suppress(Exception):
                    controller.trip(StopReason.OPERATOR)
                if stop_task is not None:
                    if not stop_task.done():
                        stop_task.cancel()
                    with contextlib.suppress(BaseException):
                        await stop_task
                    stop_task = None
                if grace_deadline is None:
                    grace_deadline = loop.time() + grace_s
                await asyncio.sleep(0)
                continue
            if dispatch_task in done:
                break
            if stop_task is not None and stop_task in done:
                cancelled = True
                stop_task = None
                if grace_deadline is None:
                    grace_deadline = loop.time() + grace_s
                continue
            if not done and grace_deadline is not None:
                continue
        value: Any = None
        error: BaseException | None = None
        if dispatch_task.done():
            if dispatch_task.cancelled():
                error = asyncio.CancelledError()
                cancelled = True
            else:
                exc = dispatch_task.exception()
                if exc is not None:
                    error = exc
                else:
                    with contextlib.suppress(Exception):
                        value = dispatch_task.result()
        if expired_reason is None and deadline_ns is not None and clock.now_ns() > deadline_ns:
            expired_reason = deadline_reason
            cancelled = True
            with contextlib.suppress(Exception):
                controller.trip(StopReason.OTHER)
        return value, error, cancelled, expired_reason
    finally:
        if stop_task is not None:
            if not stop_task.done():
                stop_task.cancel()
            with contextlib.suppress(BaseException):
                await stop_task


def _emit_timing(
    recorder: TimingRecorder | None,
    stage: Stage,
    started_ns: int,
    ended_ns: int,
    *,
    action_id: str | None = None,
) -> None:
    if recorder is None:
        return
    with contextlib.suppress(Exception):
        recorder.record(
            stage,
            started_ns=started_ns,
            ended_ns=max(started_ns, ended_ns),
            action_id=action_id,
            emit=True,
        )


@dataclass
class _PreparedStep:
    template: ExecutionTemplate
    driver: Driver
    observation: Observation
    intent: Intent
    surface: Surface
    decision: Any
    expected_bindings: dict[str, Any]
    frame: Frame | None
    started_ns: int
    approval: Approval | None = None
    approval_wait_ns: int = 0
    journal_id: str | None = None
    permit: Any = None
    permit_consumed: bool = False
    fresh_read_at_ns: int = 0
    dispatch_started_ns: int = 0
    dispatch_called: bool = False
    result: Result | None = None
    receipt: Receipt | None = None
    journal_state: str = "PREPARED"


class Executor:
    """Unified local executor used by planner, direct and skill paths."""

    def __init__(
        self,
        task: Task,
        scope: Scope,
        driver: Driver,
        *,
        registry: Registry | None,
        controller: StopController,
        authority: PermitAuthority,
        clock: Clock,
        journal: Journal | None,
        driver_owns_journal: bool,
        budget: BudgetTracker,
        budget_guard: BudgetGuard | None = None,
        run_id: str,
        surface_provider: Callable[[Intent, Observation, Task], Any] | None = None,
        frame_provider: Callable[[Observation], Frame | None] | None = None,
        approval_provider: Callable[[Intent, Any], Any] | None = None,
        confirmation_provider: Callable[[Intent, Any, Any], Any] | None = None,
        grant_provider: Callable[[Task, Observation | None], Any] | None = None,
        predispatch_check: Callable[[Intent, Observation, Task], Any] | None = None,
        driver_for_step: Callable[[Step, Observation, Task], Any] | None = None,
        driver_for_check: Callable[[Check], Driver] | None = None,
        navigation_predicate: Callable[[Check], bool] | None = None,
        reconciler: Callable[..., Any] | None = None,
        event_bus: BoundedEventBus | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        timings: TimingRecorder | None = None,
        checkpoint: Callable[[str], Any] | None = None,
        verify_wait_ns: int = VERIFY_WAIT_NS,
        navigation_wait_ns: int = NAVIGATION_WAIT_NS,
        approval_timeout_ns: int = 30_000_000_000,
    ) -> None:
        self.task = task
        self.scope = scope
        self.driver = driver
        self.registry = registry
        self.controller = controller
        self.authority = authority
        self.clock = clock
        self.journal = journal
        self.driver_owns_journal = driver_owns_journal and journal is not None
        self._owns_journal = journal is not None and not self.driver_owns_journal
        self.budget = budget
        self.run_id = run_id
        if budget_guard is None:
            caps = budget.caps
            active_ns = min(caps.max_active_ns, max(1, task.deadline_ms) * 1_000_000)
            self.budget_guard = BudgetGuard(
                clock=clock,
                tracker=budget,
                run_id=run_id,
                active_budget_ns=active_ns,
                wall_budget_ns=600_000_000_000,
            )
        else:
            self.budget_guard = budget_guard
        self.surface_provider = surface_provider
        self.frame_provider = frame_provider
        self.approval_provider = approval_provider
        self.confirmation_provider = confirmation_provider
        self.grant_provider = grant_provider
        self.predispatch_check = predispatch_check
        self.driver_for_step = driver_for_step
        self.driver_for_check = driver_for_check
        self.navigation_predicate = navigation_predicate
        self.reconciler = reconciler
        self.event_bus = event_bus
        self._own_event_bus = event_bus is None
        if self.event_bus is None:
            self.event_bus = BoundedEventBus(clock=clock)
        self.sleep = sleep if sleep is not None else asyncio.sleep
        self.timings = timings
        self.checkpoint_cb = checkpoint
        self.verify_wait_ns = verify_wait_ns
        self.navigation_wait_ns = navigation_wait_ns
        self.approval_timeout_ns = approval_timeout_ns
        self._task_digest = self._digest_task(task)
        self._seq_counter = 0
        self._dispatch_lock = threading.RLock()
        self._pending_dispatch_task: asyncio.Task[Any] | None = None
        self._current_action_id: str | None = None
        self._current_template: ExecutionTemplate | None = None
        self._current_driver: Driver = driver

    # -- context / small helpers -------------------------------------------
    @classmethod
    def from_ports(
        cls,
        task: Task,
        scope: Scope,
        ports: Any,
        *,
        controller: StopController,
        authority: PermitAuthority,
        clock: Clock,
        journal: Journal | None,
        driver_owns_journal: bool,
        budget: BudgetTracker,
        budget_guard: BudgetGuard,
        run_id: str,
        registry: Registry | None,
        timings: TimingRecorder | None,
        checkpoint: Callable[[str], Any] | None,
        driver_for_step: Callable[[Step, Observation, Task], Any] | None = None,
        driver_for_check: Callable[[Check], Driver] | None = None,
    ) -> Executor:
        return cls(
            task,
            scope,
            cast(Driver, ports.driver),
            registry=registry,
            controller=controller,
            authority=authority,
            clock=clock,
            journal=journal,
            driver_owns_journal=driver_owns_journal,
            budget=budget,
            budget_guard=budget_guard,
            run_id=run_id,
            surface_provider=getattr(ports, "surface_provider", None),
            frame_provider=getattr(ports, "frame_provider", None),
            approval_provider=getattr(ports, "approval_provider", None),
            confirmation_provider=getattr(ports, "confirmation_provider", None),
            grant_provider=getattr(ports, "grant_provider", None),
            predispatch_check=getattr(ports, "predispatch_check", None),
            driver_for_step=driver_for_step,
            driver_for_check=driver_for_check,
            navigation_predicate=getattr(ports, "navigation_predicate", None),
            reconciler=getattr(ports, "reconciler", None),
            event_bus=getattr(ports, "event_bus", None),
            sleep=getattr(ports, "sleep", None),
            timings=timings,
            checkpoint=checkpoint,
            verify_wait_ns=int(getattr(ports, "verify_wait_ns", VERIFY_WAIT_NS)),
            navigation_wait_ns=int(getattr(ports, "navigation_wait_ns", NAVIGATION_WAIT_NS)),
            approval_timeout_ns=int(getattr(ports, "approval_timeout_ns", 30_000_000_000)),
        )

    def _now_ns(self) -> int:
        value = self.clock.now_ns()
        if type(value) is not int or value < 0:
            raise ContractError("monotonic clock returned invalid nanoseconds")
        return value

    def _bounded_deadline(
        self, *, cap_ns: int | None = None, reason: str = "deadline_elapsed"
    ) -> tuple[int, str]:
        now = self._now_ns()
        wall = self.budget_guard.wall_deadline_ns
        active = now + max(1, self.budget_guard.remaining_active_ns())
        deadline = min(wall, active)
        out_reason = reason
        if wall <= active:
            out_reason = "wall_limit_exceeded"
        elif active < wall:
            out_reason = "budget_exhausted"
        if cap_ns is not None:
            cap = now + max(1, cap_ns)
            if cap < deadline:
                deadline = cap
                out_reason = reason
        return deadline, out_reason

    @staticmethod
    def _digest_task(task: Task) -> str:
        material = task.model_dump(mode="json")
        payload = repr(material).encode("utf-8", errors="strict")
        return hashlib.sha256(payload).hexdigest()

    def _require_active(self, epoch: int | None = None) -> None:
        self.controller.require_active(epoch if epoch is not None else self.controller.epoch)

    def _stopped(self) -> bool:
        return self.controller.stopped

    async def _checkpoint(self, name: str) -> None:
        if self.checkpoint_cb is not None:
            deadline, reason = self._bounded_deadline(reason="checkpoint_timeout")
            try:
                await run_bounded(
                    defer_call(self.checkpoint_cb, name),
                    clock=self.clock,
                    deadline_ns=deadline,
                    reason=reason,
                    controller=self.controller,
                    epoch=self.controller.epoch,
                )
            except StopRequested as exc:
                raise StepCancelled("stop_latched") from exc
            except DeadlineExceeded as exc:
                if exc.reason == "wall_limit_exceeded":
                    raise RunWallLimitExceeded(exc.reason) from exc
                if exc.reason == "budget_exhausted":
                    raise BudgetExceeded("task active-time budget exhausted") from exc
                raise StepCancelled(exc.reason) from exc
        try:
            self._require_active()
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc

    def _publish(self, kind: str, fields: Mapping[str, Any] | None = None) -> None:
        if self.event_bus is None:
            return
        with contextlib.suppress(Exception):
            self.event_bus.publish_nowait(kind, {"run_id": self.run_id, **dict(fields or {})})

    def _next_seq(self) -> int:
        self._seq_counter += 1
        return self._seq_counter

    def _sync_receipt_state(self, action_id: str) -> str | None:
        if self.journal is None:
            return None
        try:
            receipt = self.journal.get_receipt(action_id)
        except Exception:
            return None
        return receipt.state.value

    def _driver_for_check_impl(self, check: Check) -> Driver:
        if self.driver_for_check is not None:
            try:
                selected = self.driver_for_check(check)
                if selected is not None:
                    return selected
            except Exception:
                pass
        if self.registry is not None:
            with contextlib.suppress(Exception):
                if self.registry.get_reader(check.reader) is not None:
                    return self._current_driver
        return self._current_driver

    # -- frame, surface and grant helpers ----------------------------------
    def _frame_for(self, observation: Observation, driver: Driver) -> Frame | None:
        if self.frame_provider is not None:
            result = self.frame_provider(observation)
            if isinstance(result, Frame):
                return result
        candidate = getattr(driver, "frame", None)
        if isinstance(candidate, Frame):
            return candidate
        if observation.frame_id is not None:
            transform_getter = getattr(driver, "frame_transform", None)
            if callable(transform_getter):
                try:
                    transform = transform_getter(observation.frame_id)
                    if transform is not None and hasattr(transform, "to_contract_frame"):
                        frame = transform.to_contract_frame(observation.frame_id)
                        if isinstance(frame, Frame):
                            return frame
                except Exception:
                    return None
        return None

    def _fallback_surface(
        self,
        driver: Driver,
        observation: Observation,
        scope: Scope,
        intent: Intent,
        task: Task,
    ) -> Surface:
        if self.surface_provider is not None:
            surface = self.surface_provider(intent, observation, task)
            if isinstance(surface, Surface):
                return surface
            raise StepRefused("invalid_policy_surface", code=ErrorCode.BLOCKED)
        policy_surface = getattr(driver, "policy_surface", None)
        if callable(policy_surface):
            surface = policy_surface(observation, scope, intent, task)
            if inspect.isawaitable(surface):
                raise StepRefused("async_policy_surface_requires_provider", code=ErrorCode.BLOCKED)
            if not isinstance(surface, Surface):
                raise StepRefused("invalid_policy_surface", code=ErrorCode.BLOCKED)
            return surface
        profile = load_profile()
        origin: str | None = None
        domain: str | None = None
        if observation.lane == Lane.BROWSER:
            if not scope.origins:
                raise StepRefused("prohibition:unauthorized_domains", code=ErrorCode.REFUSAL)
            origin = scope.origins[0]
            with contextlib.suppress(Exception):
                from urllib.parse import urlparse

                parsed = urlparse(origin if "://" in origin else "https://" + origin)
                domain = parsed.hostname
        targets: dict[str, TargetSpec] = {}
        operations: dict[str, OperationSpec] = {}
        node_by_ref = {node.ref: node for node in observation.nodes}
        for node in observation.nodes:
            targets[node.ref] = TargetSpec(
                ref=node.ref,
                role=node.role,
                label=node.label,
                display_target=node.label or None,
                visible=node.visible,
                enabled=node.enabled,
            )
        target_node = node_by_ref.get(intent.target)
        base_effect = (
            Effect.READ
            if intent.op == StepOp.INSPECT
            else intent.effect
            if intent.effect != Effect.DENY
            else Effect.READ
        )
        reversible = base_effect == Effect.DRAFT and intent.op in (
            StepOp.FILL,
            StepOp.CLICK,
            StepOp.SCROLL,
            StepOp.POINT,
        )
        op_spec = OperationSpec(
            id=f"{observation.lane.value}.{intent.op.value}",
            effect=base_effect,
            reversible=reversible,
            known_effect=True,
            tags=frozenset(),
            role=target_node.role if target_node is not None else None,
        )
        operations[intent.target] = op_spec
        targets.setdefault(
            intent.target,
            TargetSpec(
                ref=intent.target,
                role=target_node.role if target_node is not None else "surface",
                label=target_node.label if target_node is not None else observation.surface,
                visible=True,
                enabled=True,
            ),
        )
        watchdog = (
            WatchdogHealth.physical_ready(mode="native")
            if observation.lane == Lane.DESKTOP
            else WatchdogHealth.managed_ready()
        )
        current_template = self._current_template
        slot_bindings = (
            {arg.name: arg.slot for arg in current_template.step.args}
            if current_template is not None
            else {}
        )
        return Surface(
            scope=scope,
            account=scope.account,
            lane=observation.lane,
            surface=observation.surface,
            origin=origin,
            domain=domain,
            targets=targets,
            operations=operations,
            profile=profile,
            controller=self.controller,
            authority=self.authority,
            watchdog=watchdog,
            slot_bindings=slot_bindings,
            resource_version=observation.revision,
            physical=observation.lane == Lane.DESKTOP,
            attended=True,
            unattended=False,
        )

    def _expected_bindings(self, step: Step, task: Task) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for arg in step.args:
            slot = task.slots.get(arg.slot)
            if slot is None:
                raise StepRefused("binding_slot_missing", code=ErrorCode.INVALID)
            out[arg.name] = slot.value
        return out

    def _check_grant(self, observation: Observation | None) -> bool:
        if self.grant_provider is None:
            return True
        try:
            grant = self.grant_provider(self.task, observation)
        except Exception:
            return False
        if grant is None:
            return True
        if isinstance(grant, bool):
            return grant
        if getattr(grant, "revoked", False) or getattr(grant, "denied", False):
            return False
        checker_skill = getattr(grant, "allows_skill", None)
        if callable(checker_skill):
            target = self._current_template.step.target if self._current_template else None
            if target is not None:
                with contextlib.suppress(Exception):
                    if not checker_skill(target):
                        return False
        checker_op = getattr(grant, "allows_operation", None)
        if callable(checker_op):
            target = self._current_template.step.target if self._current_template else None
            if target is not None:
                with contextlib.suppress(Exception):
                    if not checker_op(target):
                        return False
        return True

    # -- preparing one step ------------------------------------------------
    async def _prepare_step(
        self,
        template: ExecutionTemplate,
        observation: Observation,
    ) -> _PreparedStep:
        step = template.step
        if not isinstance(step, Step):
            raise StepRefused("invalid_step", code=ErrorCode.INVALID)
        self._current_template = template
        self.budget_guard.check_wall(self.controller)
        guard_started = self._now_ns()
        driver: Driver = self.driver
        step_observation = observation
        if self.driver_for_step is not None:
            try:
                selected = self.driver_for_step(step, observation, self.task)
                if inspect.isawaitable(selected):
                    selected = await selected
            except StepRefused:
                raise
            except StopRequested as exc:
                raise StepCancelled("stop_latched") from exc
            except Exception as exc:
                raise StepRefused(
                    "lane_change_unavailable", code=ErrorCode.UNAVAILABLE, detail=str(exc)[:120]
                ) from exc
            if isinstance(selected, tuple) and len(selected) == 2:
                driver = cast(Driver, selected[0])
                if isinstance(selected[1], Observation):
                    step_observation = selected[1]
            elif selected is not None:
                driver = cast(Driver, selected)
        self._current_driver = driver
        self._require_active()
        await self._checkpoint("prepare")
        if (
            not isinstance(step_observation, Observation)
            or step_observation.scope_id != self.task.scope_id
            or step_observation.scope_id != self.scope.id
        ):
            raise StepRefused("observation_scope_mismatch", code=ErrorCode.MISMATCH)
        if step_observation.run_id != self.run_id:
            # Drivers own their observation run_id; adopt it when run_id was local.
            self.run_id = step_observation.run_id
        frame = self._frame_for(step_observation, driver)
        try:
            validate_step_context(step, step_observation, self.task, self.registry, frame)
        except DeskAgentError as exc:
            raise StepRefused(exc.code.value.lower(), code=exc.code, detail=str(exc)[:120]) from exc
        now = self._now_ns()
        if now - step_observation.observed_ns > STALE_OBSERVATION_NS:
            raise StepRefused("stale_observation", code=ErrorCode.STALE)
        remaining_active_ns = self.budget_guard.remaining_active_ns()
        timeout_ns = min(template.timeout_ms * 1_000_000, max(1, remaining_active_ns))
        timeout_ms = max(1, min(template.timeout_ms, max(1, timeout_ns // 1_000_000)))
        pause_budget_ns = max(
            0,
            min(
                self.approval_timeout_ns,
                max(0, self.budget_guard.wall_deadline_ns - now),
            ),
        )
        wall_remaining_ns = max(1, self.budget_guard.wall_deadline_ns - now)
        resolve_deadline_ms = max(
            1,
            min(
                timeout_ms + pause_budget_ns // 1_000_000,
                max(1, wall_remaining_ns // 1_000_000),
            ),
        )
        resolve_task = self.task.model_copy(update={"deadline_ms": resolve_deadline_ms})
        try:
            raw_intent = await _call_sync_or_async(
                driver.resolve, step, step_observation, resolve_task
            )
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc
        except DeskAgentError as exc:
            raise StepRefused(exc.code.value.lower(), code=exc.code, detail=str(exc)[:120]) from exc
        except Exception as exc:
            raise StepRefused(
                "resolution_failed", code=ErrorCode.INVALID, detail=str(exc)[:120]
            ) from exc
        if not isinstance(raw_intent, Intent):
            raise StepRefused("invalid_resolved_intent", code=ErrorCode.INVALID)
        intent = raw_intent
        expected_bindings = self._expected_bindings(step, self.task)
        if dict(intent.bindings) != expected_bindings:
            raise StepRefused("resolution_authority_mismatch", code=ErrorCode.MISMATCH)
        now = self._now_ns()
        if (
            intent.op != step.op
            or intent.target != step.target
            or intent.scope_id != self.task.scope_id
            or intent.revision != step_observation.revision
            or intent.lane != step_observation.lane
            or intent.run_id != step_observation.run_id
            or intent.epoch != self.controller.epoch
            or intent.deadline_ns <= now
            or intent.deadline_ns
            > min(
                self.budget_guard.wall_deadline_ns,
                now + template.timeout_ms * 1_000_000 + self.approval_timeout_ns,
            )
            + 20_000_000
        ):
            raise StepRefused("resolution_authority_mismatch", code=ErrorCode.MISMATCH)
        if not self._check_grant(step_observation):
            raise StepRefused("grant_revoked", code=ErrorCode.REFUSAL)
        self._require_active()
        await self._checkpoint("resolved")
        try:
            raw_surface = self._fallback_surface(
                driver, step_observation, self.scope, intent, self.task
            )
            if inspect.isawaitable(raw_surface):
                raw_surface = await raw_surface
            surface = raw_surface
            if not isinstance(surface, Surface):
                raise StepRefused("invalid_policy_surface", code=ErrorCode.BLOCKED)
        except StepRefused:
            raise
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc
        except DeskAgentError as exc:
            raise StepRefused("policy_surface_unavailable", code=exc.code) from exc
        except Exception as exc:
            raise StepRefused(
                "policy_surface_unavailable", code=ErrorCode.UNAVAILABLE, detail=str(exc)[:120]
            ) from exc
        from ..safety.policy import classify

        try:
            decision = classify(intent, self.task, surface)
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc
        except DeskAgentError as exc:
            raise StepRefused("policy_refused", code=exc.code) from exc
        except Exception as exc:
            raise StepRefused(
                "policy_classification_failed", code=ErrorCode.UNAVAILABLE, detail=str(exc)[:120]
            ) from exc
        if not decision.allowed:
            with contextlib.suppress(Exception):
                from ..safety.scope import DECISIONS

                DECISIONS.pop(intent.action_id)
            raise StepRefused(str(decision.reason), code=ErrorCode.REFUSAL)
        self._require_active()
        await self._checkpoint("classified")
        _emit_timing(
            self.timings, Stage.GUARD, guard_started, self._now_ns(), action_id=intent.action_id
        )
        return _PreparedStep(
            template=template,
            driver=driver,
            observation=step_observation,
            intent=intent,
            surface=surface,
            decision=decision,
            expected_bindings=expected_bindings,
            frame=frame,
            started_ns=now,
        )

    # -- approval, recheck, fresh-read -------------------------------------
    def _invalidate_decision(self, action_id: str) -> None:
        with contextlib.suppress(Exception):
            from ..safety.scope import DECISIONS

            DECISIONS.pop(action_id)

    async def _obtain_approval(self, item: _PreparedStep) -> Approval | None:
        decision = item.decision
        if not decision.requires_approval:
            return None
        if self.approval_provider is None:
            raise StepRefused("approval_required", code=ErrorCode.REFUSAL)
        await self._checkpoint("approval_requested")
        pause_started = self.budget_guard.pause_active()
        queue_started = self._now_ns()
        approval_deadline = pause_started + self.approval_timeout_ns
        wall_deadline = self.budget_guard.wall_deadline_ns
        if wall_deadline <= approval_deadline:
            provider_deadline = wall_deadline
            provider_reason = "wall_limit_exceeded"
        else:
            provider_deadline = approval_deadline
            provider_reason = "approval_expired"

        provider = self.approval_provider

        try:
            approval = await run_bounded(
                defer_call(provider, item.intent, decision),
                clock=self.clock,
                deadline_ns=provider_deadline,
                reason=provider_reason,
                controller=self.controller,
                epoch=item.intent.epoch,
            )
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc
        except DeadlineExceeded as exc:
            if exc.reason == "wall_limit_exceeded":
                raise RunWallLimitExceeded(exc.reason) from exc
            raise StepRefused("approval_expired", code=ErrorCode.REFUSAL) from exc
        except Exception:
            approval = None
        finally:
            self.budget_guard.resume_active()
            _emit_timing(
                self.timings,
                Stage.QUEUE,
                queue_started,
                self._now_ns(),
                action_id=item.intent.action_id,
            )
        wall = self._now_ns()
        item.approval_wait_ns = max(0, wall - pause_started)
        if wall > wall_deadline:
            raise RunWallLimitExceeded("hard wall limit elapsed")
        if wall - pause_started > self.approval_timeout_ns:
            raise StepRefused("approval_expired", code=ErrorCode.REFUSAL)
        await self._checkpoint("approval_returned")
        self._require_active()
        if not isinstance(approval, Approval):
            raise StepRefused("approval_required", code=ErrorCode.REFUSAL)
        now = self._now_ns()
        if now > approval.expires_ns:
            raise StepRefused("approval_expired", code=ErrorCode.REFUSAL)
        return approval

    async def _recheck_after_await(
        self,
        item: _PreparedStep,
        approval: Approval | None,
    ) -> None:
        self.budget_guard.check_wall(self.controller)
        await self._checkpoint("recheck")
        self._require_active()
        if self._digest_task(self.task) != self._task_digest:
            raise StepRefused("task_changed_after_review", code=ErrorCode.REFUSAL)
        expected = self._expected_bindings(item.template.step, self.task)
        if expected != dict(item.intent.bindings):
            raise StepRefused("binding_changed_after_review", code=ErrorCode.REFUSAL)
        if not self._check_grant(item.observation):
            raise StepRefused("grant_revoked", code=ErrorCode.REFUSAL)
        try:
            raw_surface = self._fallback_surface(
                item.driver, item.observation, self.scope, item.intent, self.task
            )
            if inspect.isawaitable(raw_surface):
                raw_surface = await raw_surface
            surface = raw_surface
            if not isinstance(surface, Surface):
                raise StepRefused("invalid_policy_surface", code=ErrorCode.BLOCKED)
            from ..safety.policy import classify

            decision = classify(item.intent, self.task, surface)
        except StepRefused:
            raise
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc
        except Exception as exc:
            raise StepRefused(
                "policy_recheck_failed", code=ErrorCode.REFUSAL, detail=str(exc)[:120]
            ) from exc
        if not decision.allowed:
            raise StepRefused(str(decision.reason), code=ErrorCode.REFUSAL)
        if (
            decision_operation_bytes(decision, item.intent)
            != decision_operation_bytes(item.decision, item.intent)
            or decision.effect != item.decision.effect
            or decision.requires_approval != item.decision.requires_approval
            or decision.policy_revision != item.decision.policy_revision
            or decision.profile_digest != item.decision.profile_digest
        ):
            raise StepRefused("policy_changed_after_review", code=ErrorCode.REFUSAL)
        item.decision = decision
        item.surface = surface
        if approval is not None:
            if approval.used:
                raise StepRefused("approval_reused", code=ErrorCode.REFUSAL)
            now = self._now_ns()
            if now > approval.expires_ns:
                raise StepRefused("approval_expired", code=ErrorCode.REFUSAL)
        self._require_active()

    async def _fresh_read_before_write(self, item: _PreparedStep) -> None:
        decision = item.decision
        intent = item.intent
        is_write = decision.effect in (Effect.DRAFT, Effect.COMMIT) or intent.effect in (
            Effect.DRAFT,
            Effect.COMMIT,
        )
        now = self._now_ns()
        obs_age = now - item.observation.observed_ns
        if not is_write:
            if obs_age > STALE_OBSERVATION_NS:
                raise StepRefused("stale_observation", code=ErrorCode.STALE)
            return
        if self.predispatch_check is not None:
            deadline, reason = self._bounded_deadline(
                cap_ns=self.approval_timeout_ns, reason="predispatch_check_timeout"
            )
            try:
                checked = await run_bounded(
                    _as_coro(self.predispatch_check(intent, item.observation, self.task)),
                    clock=self.clock,
                    deadline_ns=deadline,
                    reason=reason,
                    controller=self.controller,
                    epoch=intent.epoch,
                )
            except StopRequested as exc:
                raise StepCancelled("stop_latched") from exc
            except DeadlineExceeded as exc:
                if exc.reason == "wall_limit_exceeded":
                    raise RunWallLimitExceeded(exc.reason) from exc
                if exc.reason == "budget_exhausted":
                    raise BudgetExceeded("task active-time budget exhausted") from exc
                raise StepRefused("predispatch_check_failed", code=ErrorCode.REFUSAL) from exc
            except Exception as exc:
                raise StepRefused(
                    "predispatch_check_failed", code=ErrorCode.REFUSAL, detail=str(exc)[:120]
                ) from exc
            self._require_active()
            if checked is not True:
                raise StepRefused("predispatch_check_failed", code=ErrorCode.REFUSAL)
            if self._digest_task(self.task) != self._task_digest:
                raise StepRefused("task_changed_after_review", code=ErrorCode.REFUSAL)
        fresh_checker = getattr(item.driver, "fresh_identity_check", None)
        if callable(fresh_checker):
            deadline, reason = self._bounded_deadline(
                cap_ns=FRESH_READ_NS, reason="fresh_read_timeout"
            )
            try:
                ok = await run_bounded(
                    defer_call(
                        _call_sync_or_async,
                        fresh_checker,
                        intent,
                        item.observation,
                        self.task,
                    ),
                    clock=self.clock,
                    deadline_ns=deadline,
                    reason=reason,
                    controller=self.controller,
                    epoch=intent.epoch,
                )
            except StopRequested as exc:
                raise StepCancelled("stop_latched") from exc
            except DeadlineExceeded as exc:
                if exc.reason == "wall_limit_exceeded":
                    raise RunWallLimitExceeded(exc.reason) from exc
                if exc.reason == "budget_exhausted":
                    raise BudgetExceeded("task active-time budget exhausted") from exc
                raise StepRefused("fresh_identity_check_failed", code=ErrorCode.STALE) from exc
            except Exception as exc:
                raise StepRefused(
                    "fresh_identity_check_failed", code=ErrorCode.STALE, detail=str(exc)[:120]
                ) from exc
            if ok is not True:
                raise StepRefused("stale_observation", code=ErrorCode.STALE)
            item.fresh_read_at_ns = self._now_ns()
            return
        if not self.task.checks:
            if obs_age > STALE_OBSERVATION_NS:
                raise StepRefused("stale_observation", code=ErrorCode.STALE)
            raise StepRefused("fresh_read_required", code=ErrorCode.STALE)
        check = self.task.checks[0]
        if is_image_only_check(check):
            raise StepRefused("image_hash_is_not_evidence", code=ErrorCode.BLOCKED)
        now = self._now_ns()
        deadline = min(
            now + FRESH_READ_NS,
            now + max(1, self.budget_guard.remaining_wall_ns()),
        )
        bound_deadline, bound_reason = self._bounded_deadline(
            cap_ns=FRESH_READ_NS, reason="fresh_read_timeout"
        )
        try:
            verdict = await run_bounded(
                _call_sync_or_async(self._driver_for_check_impl(check).read, check, deadline),
                clock=self.clock,
                deadline_ns=min(deadline, bound_deadline),
                reason=bound_reason,
                controller=self.controller,
                epoch=intent.epoch,
            )
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc
        except DeadlineExceeded as exc:
            if exc.reason == "wall_limit_exceeded":
                raise RunWallLimitExceeded(exc.reason) from exc
            if exc.reason == "budget_exhausted":
                raise BudgetExceeded("task active-time budget exhausted") from exc
            raise StepRefused("fresh_read_unavailable", code=ErrorCode.STALE) from exc
        except Exception as exc:
            raise StepRefused(
                "fresh_read_unavailable", code=ErrorCode.STALE, detail=str(exc)[:120]
            ) from exc
        self._require_active()
        now = self._now_ns()
        valid, reason, _ = validate_verdict(
            verdict,
            check,
            not_before_ns=now - FRESH_READ_NS,
            now_ns=now,
            require_pass=False,
        )
        if not valid:
            raise StepRefused(
                "stale_observation"
                if reason in ("stale_verdict", "future_verdict")
                else "fresh_read_invalid",
                code=ErrorCode.STALE,
            )
        if (
            obs_age > STALE_OBSERVATION_NS
            and now - cast(Verdict, verdict).observed_ns > FRESH_READ_NS
        ):
            raise StepRefused("stale_observation", code=ErrorCode.STALE)
        await self._checkpoint("fresh_read")

    # -- journal helpers ---------------------------------------------------
    def _journal_begin(self, item: _PreparedStep) -> str | None:
        if not self._owns_journal or self.journal is None:
            return None
        try:
            self.journal.ensure_run(
                item.intent.run_id,
                self.scope,
                profile=self.task.profile,
                policy_rev=int(item.decision.policy_revision),
                epoch=int(item.intent.epoch),
            )
            receipt = self.journal.begin(
                item.intent,
                profile=self.task.profile,
                policy_rev=int(item.decision.policy_revision),
            )
        except ConflictingUnresolvedWrite as exc:
            raise StepRefused("unresolved_write_conflict", code=ErrorCode.BLOCKED) from exc
        except JournalError as exc:
            raise StepRefused("receipt_persist_failed", code=ErrorCode.BLOCKED) from exc
        item.journal_id = str(receipt.id)
        item.journal_state = receipt.state.value
        return item.journal_id

    def _journal_advance(
        self,
        item: _PreparedStep,
        current: str,
        next_state: str,
        evidence: Mapping[str, Any] | None = None,
    ) -> bool:
        if not self._owns_journal or self.journal is None or item.journal_id is None:
            return True
        try:
            self.journal.advance(
                item.journal_id,
                ActionState(current),
                ActionState(next_state),
                dict(evidence) if evidence is not None else None,
            )
        except JournalError:
            return False
        item.journal_state = next_state
        return True

    def _safe_ref(self, action_id: str, prefix: str) -> str:
        candidate = f"{prefix}:{action_id.replace('-', '')[:16]}"
        return (
            candidate
            if is_resource_ref(candidate)
            else f"{prefix}:{action_id.replace('-', '')[:8]}"
        )

    def _receipt_for(
        self,
        item: _PreparedStep,
        state: str,
        *,
        result: Result | None = None,
        effect: str = "none",
        evidence_ref: str | None = None,
        check_ref: str | None = None,
        ended_ns: int | None = None,
    ) -> Receipt:
        return Receipt(
            action_id=item.intent.action_id,
            run_id=item.intent.run_id,
            seq=self._next_seq(),
            step_index=item.template.step_index,
            op=item.intent.op.value,
            lane=item.intent.lane.value,
            target_ref=item.intent.target,
            state=state,
            result_status=result.status.value if result is not None else None,
            result_code=result.code.value if result is not None else None,
            effect=effect,
            evidence_ref=evidence_ref,
            intent_digest=sha256_intent(item.intent),
            journal_receipt_id=item.journal_id
            or (item.intent.action_id if self.driver_owns_journal else None),
            check_ref=check_ref if check_ref is not None and is_resource_ref(check_ref) else None,
            started_ns=item.started_ns,
            ended_ns=ended_ns if ended_ns is not None else self._now_ns(),
        )

    def _finish_abandon(
        self,
        item: _PreparedStep,
        *,
        reason: str,
        code: ErrorCode,
    ) -> Receipt:
        if item.journal_id is not None and item.journal_state == "PREPARED":
            self._journal_advance(item, "PREPARED", "FAILED", {"reason": reason})
        elif item.journal_id is not None and item.journal_state == "ISSUING":
            self._journal_advance(
                item,
                "ISSUING",
                "FAILED",
                {
                    "read_back": True,
                    "evidence_ref": self._safe_ref(item.intent.action_id, "abort"),
                    "reason": "pre_dispatch_failure",
                    "code": code.value,
                    "effect": "none",
                    "outcome": "failed",
                },
            )
        self._invalidate_decision(item.intent.action_id)
        self._publish("action_failed", {"action_id": item.intent.action_id})
        return self._receipt_for(
            item,
            "FAILED",
            effect="none",
            evidence_ref=self._safe_ref(item.intent.action_id, "abort"),
            check_ref=self._safe_ref(item.intent.action_id, "abort"),
        )

    async def _wait_for_dispatch_task(
        self,
        dispatch_task: asyncio.Task[Any],
        *,
        deadline_ns: int | None = None,
        deadline_reason: str = "deadline_elapsed",
        grace_s: float = 1.0,
    ) -> tuple[Any, BaseException | None, bool, str | None]:
        return await wait_issued_dispatch(
            dispatch_task,
            controller=self.controller,
            clock=self.clock,
            deadline_ns=deadline_ns,
            deadline_reason=deadline_reason,
            grace_s=grace_s,
        )

    async def _dispatch_prepared(self, item: _PreparedStep) -> DispatchOutcome:
        """Persist ISSUING, authorize/consume and send exactly one driver call."""
        approval = await self._obtain_approval(item)
        item.approval = approval
        await self._recheck_after_await(item, approval)
        await self._fresh_read_before_write(item)
        self._require_active()
        if item.decision.effect in (Effect.DRAFT, Effect.COMMIT):
            if item.fresh_read_at_ns <= 0:
                item.fresh_read_at_ns = self._now_ns()
            if self._now_ns() - item.fresh_read_at_ns > FRESH_READ_NS:
                raise StepRefused("fresh_read_required", code=ErrorCode.STALE)
        if item.decision.effect in (Effect.DRAFT, Effect.COMMIT) and self.journal is None:
            raise StepRefused("journal_required", code=ErrorCode.BLOCKED)
        self.budget_guard.consume_primitive(self.controller)
        try:
            self._journal_begin(item)
        except StepRefused:
            self._invalidate_decision(item.intent.action_id)
            raise
        await self._checkpoint("prepared")
        if self._stopped():
            receipt = self._finish_abandon(item, reason="interrupted", code=ErrorCode.INTERRUPTED)
            raise StepCancelled("stop_latched", receipt=receipt)
        if (
            item.decision.effect in (Effect.DRAFT, Effect.COMMIT)
            and self._now_ns() - item.fresh_read_at_ns > FRESH_READ_NS
        ):
            receipt = self._finish_abandon(
                item, reason="pre_dispatch_failure", code=ErrorCode.STALE
            )
            self._invalidate_decision(item.intent.action_id)
            return DispatchOutcome(
                receipt=receipt,
                result=None,
                reason="fresh_read_required",
                error_code=ErrorCode.STALE.value,
            )
        if not self._journal_advance(item, "PREPARED", "ISSUING"):
            receipt = self._finish_abandon(
                item, reason="pre_dispatch_failure", code=ErrorCode.BLOCKED
            )
            self._invalidate_decision(item.intent.action_id)
            return DispatchOutcome(
                receipt=receipt,
                result=None,
                needs_review=True,
                reason="receipt_persist_failed",
                error_code=ErrorCode.BLOCKED.value,
            )
        await self._checkpoint("issuing")
        if self._stopped():
            receipt = self._finish_abandon(item, reason="interrupted", code=ErrorCode.INTERRUPTED)
            raise StepCancelled("stop_latched", receipt=receipt)
        self._require_active()
        # Authorize under the writer/handoff lock immediately before dispatch.
        try:
            permit = authorize(
                item.intent,
                approval if item.decision.requires_approval else None,
                decision=item.decision,
                authority=self.authority,
            )
        except StopRequested as exc:
            receipt = self._finish_abandon(item, reason="interrupted", code=ErrorCode.INTERRUPTED)
            raise StepCancelled("stop_latched", receipt=receipt) from exc
        except (PermitError, ApprovalError, PolicyDenied, SafetyError):
            receipt = self._finish_abandon(item, reason="refused", code=ErrorCode.REFUSAL)
            return DispatchOutcome(
                receipt=receipt,
                result=None,
                reason="permit_refused",
                error_code=ErrorCode.REFUSAL.value,
                needs_review=False,
            )
        except Exception:
            receipt = self._finish_abandon(
                item, reason="pre_dispatch_failure", code=ErrorCode.REFUSAL
            )
            return DispatchOutcome(
                receipt=receipt,
                result=None,
                reason="authorization_failed",
                error_code=ErrorCode.REFUSAL.value,
            )
        item.permit = permit
        driver_manages = _driver_manages_dispatch(item.driver)
        with self.controller.handoff_lock:
            try:
                self.controller.require_active(item.intent.epoch)
            except StopRequested as exc:
                receipt = self._finish_abandon(
                    item, reason="interrupted", code=ErrorCode.INTERRUPTED
                )
                raise StepCancelled("stop_latched", receipt=receipt) from exc
            if not driver_manages:
                try:
                    consume(permit, item.intent, item.intent.epoch, authority=self.authority)
                except StopRequested as exc:
                    receipt = self._finish_abandon(
                        item, reason="interrupted", code=ErrorCode.INTERRUPTED
                    )
                    raise StepCancelled("stop_latched", receipt=receipt) from exc
                except PermitError:
                    receipt = self._finish_abandon(item, reason="refused", code=ErrorCode.REFUSAL)
                    return DispatchOutcome(
                        receipt=receipt,
                        result=None,
                        reason="permit_refused",
                        error_code=ErrorCode.REFUSAL.value,
                    )
                item.permit_consumed = True
                self.controller.record_issued(item.intent)
        await self._checkpoint("permit_authorized")
        if self._stopped():
            receipt = self._finish_abandon(item, reason="interrupted", code=ErrorCode.INTERRUPTED)
            if not driver_manages:
                self.controller.reconcile_issued(item.intent.action_id, outcome="not_dispatched")
            raise StepCancelled("stop_latched", receipt=receipt)
        if (
            item.decision.effect in (Effect.DRAFT, Effect.COMMIT)
            and self._now_ns() - item.fresh_read_at_ns > FRESH_READ_NS
        ):
            receipt = self._finish_abandon(
                item, reason="pre_dispatch_failure", code=ErrorCode.STALE
            )
            if not driver_manages:
                self.controller.reconcile_issued(item.intent.action_id, outcome="not_dispatched")
            self._invalidate_decision(item.intent.action_id)
            return DispatchOutcome(
                receipt=receipt,
                result=None,
                reason="fresh_read_required",
                error_code=ErrorCode.STALE.value,
            )
        dispatch_started = self._now_ns()
        item.dispatch_started_ns = dispatch_started
        await self._checkpoint("dispatch_start")
        if self._stopped():
            receipt = self._finish_abandon(item, reason="interrupted", code=ErrorCode.INTERRUPTED)
            if not driver_manages:
                self.controller.reconcile_issued(item.intent.action_id, outcome="not_dispatched")
            raise StepCancelled("stop_latched", receipt=receipt)

        async def guarded() -> Result:
            self.controller.require_active(item.intent.epoch)
            if self._stopped():
                raise StopRequested("stop latched before dispatch")
            item.dispatch_called = True
            dispatch_call: Any = item.driver.dispatch
            raw = dispatch_call(item.intent, item.permit)
            if inspect.isawaitable(raw):
                awaited: Any = await raw
                return cast(Result, awaited)
            return cast(Result, raw)

        dispatch_deadline, dispatch_reason = self._bounded_deadline(reason="dispatch_timeout")
        active_exec_cap = dispatch_started + item.template.timeout_ms * 1_000_000
        if active_exec_cap < dispatch_deadline:
            dispatch_deadline = active_exec_cap
            dispatch_reason = "dispatch_timeout"
        if item.intent.deadline_ns < dispatch_deadline:
            dispatch_deadline = item.intent.deadline_ns
            dispatch_reason = "dispatch_timeout"
        if dispatch_started > dispatch_deadline:
            receipt = self._finish_abandon(
                item, reason="pre_dispatch_failure", code=ErrorCode.TIMEOUT
            )
            self._invalidate_decision(item.intent.action_id)
            if not driver_manages:
                self.controller.reconcile_issued(item.intent.action_id, outcome="not_dispatched")
            return DispatchOutcome(
                receipt=receipt,
                result=None,
                reason="deadline_elapsed",
                error_code=ErrorCode.TIMEOUT.value,
            )
        dispatch_task = asyncio.create_task(guarded())
        self._pending_dispatch_task = dispatch_task
        try:
            (
                outcome_value,
                error,
                cancelled,
                expired_reason,
            ) = await self._wait_for_dispatch_task(
                dispatch_task,
                deadline_ns=dispatch_deadline,
                deadline_reason=dispatch_reason,
            )
        finally:
            self._pending_dispatch_task = None
        if expired_reason is not None:
            cancelled = True
        dispatch_ended = self._now_ns()
        _emit_timing(
            self.timings,
            Stage.DISPATCH,
            dispatch_started,
            dispatch_ended,
            action_id=item.intent.action_id,
        )
        await self._checkpoint("dispatch_returned")
        stopped = self._stopped() or self.controller.epoch != item.intent.epoch
        if cancelled or stopped:
            return self._after_stopped_dispatch(
                item,
                result=outcome_value if error is None else None,
                dispatch_called=item.dispatch_called,
                driver_manages=driver_manages,
                cancelled_by_task=cancelled,
            )
        if error is not None:
            # An exception after ISSUING is an unknown effect; never replay.
            return self._mark_uncertain(
                item,
                result=None,
                reason="dispatch_exception",
                code=ErrorCode.UNCERTAIN,
                driver_manages=driver_manages,
            )
        if not isinstance(outcome_value, Result):
            return self._mark_uncertain(
                item,
                result=None,
                reason="invalid_driver_result",
                code=ErrorCode.UNCERTAIN,
                driver_manages=driver_manages,
            )
        result = outcome_value
        if result.action_id != item.intent.action_id:
            return self._mark_uncertain(
                item,
                result=None,
                reason="result_action_mismatch",
                code=ErrorCode.UNCERTAIN,
                driver_manages=driver_manages,
            )
        item.result = result
        if result.status == ResultStatus.REFUSED:
            evidence = result.evidence_ref or self._safe_ref(item.intent.action_id, "refused")
            if not self._journal_advance(
                item,
                "ISSUING",
                "FAILED",
                {
                    "read_back": True,
                    "evidence_ref": evidence,
                    "reason": "refused",
                    "code": result.code.value,
                    "effect": "none",
                    "outcome": "failed",
                },
            ):
                return self._mark_review(
                    item,
                    result=result,
                    reason="durable_transition_failed",
                    code=ErrorCode.UNCERTAIN,
                    driver_manages=driver_manages,
                )
            if not driver_manages:
                self.controller.reconcile_issued(item.intent.action_id, outcome="refused")
            synced = self._sync_receipt_state(item.intent.action_id)
            state = synced if synced in ("FAILED", "BLOCKED") else "FAILED"
            receipt = self._receipt_for(
                item,
                state,
                result=result,
                effect="none",
                evidence_ref=evidence,
                check_ref=evidence,
            )
            self._publish("action_refused", {"action_id": item.intent.action_id})
            return DispatchOutcome(
                receipt=receipt,
                result=result,
                reason=result.code.value.lower(),
                error_code=result.code.value,
                needs_review=state == "BLOCKED",
            )
        if result.status == ResultStatus.UNKNOWN:
            return self._mark_uncertain(
                item,
                result=result,
                reason="unknown_effect",
                code=result.code,
                driver_manages=driver_manages,
            )
        # OK result: ACK before verification.
        if not self._journal_advance(
            item,
            "ISSUING",
            "ACK",
            {
                "code": "OK",
                "effect": result.effect.value,
                "outcome": "ack",
            },
        ):
            return self._mark_uncertain(
                item,
                result=result,
                reason="durable_ack_failed",
                code=ErrorCode.UNCERTAIN,
                driver_manages=driver_manages,
            )
        item.journal_state = "ACK"
        await self._checkpoint("ack")
        if self._stopped() or self.controller.epoch != item.intent.epoch:
            synced = self._sync_receipt_state(item.intent.action_id)
            state = "UNCERTAIN" if synced == "UNCERTAIN" else "ACK"
            receipt = self._receipt_for(
                item,
                state,
                result=result,
                effect=item.decision.effect.value,
                evidence_ref=result.evidence_ref,
                check_ref=result.evidence_ref,
            )
            raise StepCancelled("stop_latched", post_dispatch=True, receipt=receipt)
        return DispatchOutcome(
            receipt=self._receipt_for(
                item,
                "ACK",
                result=result,
                effect=item.decision.effect.value,
                evidence_ref=result.evidence_ref,
                check_ref=result.evidence_ref,
            ),
            result=result,
        )

    def _after_stopped_dispatch(
        self,
        item: _PreparedStep,
        *,
        result: Result | None,
        dispatch_called: bool,
        driver_manages: bool,
        cancelled_by_task: bool,
    ) -> DispatchOutcome:
        del driver_manages
        if not dispatch_called:
            receipt = self._finish_abandon(item, reason="interrupted", code=ErrorCode.INTERRUPTED)
            self.controller.reconcile_issued(item.intent.action_id, outcome="not_dispatched")
            return DispatchOutcome(
                receipt=receipt,
                result=None,
                cancelled=True,
                reason="stop_latched",
                error_code=ErrorCode.INTERRUPTED.value,
            )
        if isinstance(result, Result) and result.status == ResultStatus.REFUSED:
            evidence = result.evidence_ref or self._safe_ref(item.intent.action_id, "refused")
            self._journal_advance(
                item,
                "ISSUING",
                "FAILED",
                {
                    "read_back": True,
                    "evidence_ref": evidence,
                    "reason": "interrupted",
                    "code": result.code.value,
                    "effect": "none",
                    "outcome": "failed",
                },
            )
            receipt = self._receipt_for(
                item,
                "FAILED",
                result=result,
                effect="none",
                evidence_ref=evidence,
                check_ref=evidence,
            )
            return DispatchOutcome(
                receipt=receipt,
                result=result,
                cancelled=True,
                reason="stop_latched",
                error_code=ErrorCode.INTERRUPTED.value,
            )
        if item.journal_state == "ISSUING":
            self._journal_advance(
                item,
                "ISSUING",
                "UNCERTAIN",
                {
                    "reason": "interrupted",
                    "code": ErrorCode.INTERRUPTED.value,
                    "outcome": "uncertain",
                },
            )
        elif item.journal_state == "ACK":
            self._journal_advance(
                item,
                "ACK",
                "BLOCKED",
                {"reason": "manual_reconciliation_required", "outcome": "blocked"},
            )
        synced = self._sync_receipt_state(item.intent.action_id)
        state = synced if synced in ("UNCERTAIN", "BLOCKED", "ACK") else "UNCERTAIN"
        receipt = self._receipt_for(
            item,
            state,
            result=result,
            effect=item.decision.effect.value,
            evidence_ref=result.evidence_ref if result is not None else None,
        )
        return DispatchOutcome(
            receipt=receipt,
            result=result,
            cancelled=True,
            uncertain=True,
            needs_review=cancelled_by_task or state != "UNCERTAIN",
            reason="stop_latched",
            error_code=ErrorCode.INTERRUPTED.value,
        )

    def _mark_uncertain(
        self,
        item: _PreparedStep,
        *,
        result: Result | None,
        reason: str,
        code: ErrorCode,
        driver_manages: bool,
    ) -> DispatchOutcome:
        del driver_manages
        self._journal_advance(
            item,
            item.journal_state
            if item.journal_state in ("ISSUING", "ACK", "UNCERTAIN")
            else "ISSUING",
            "UNCERTAIN",
            {"reason": "uncertain", "code": code.value, "outcome": "uncertain"},
        )
        synced = self._sync_receipt_state(item.intent.action_id)
        state = synced if synced in ("UNCERTAIN", "BLOCKED", "ISSUING", "ACK") else "UNCERTAIN"
        receipt = self._receipt_for(
            item,
            state,
            result=result,
            effect=item.decision.effect.value if result is not None else "possible",
            evidence_ref=result.evidence_ref if result is not None else None,
        )
        return DispatchOutcome(
            receipt=receipt,
            result=result,
            uncertain=True,
            needs_review=True,
            reason=reason,
            error_code=code.value,
        )

    def _mark_review(
        self,
        item: _PreparedStep,
        *,
        result: Result | None,
        reason: str,
        code: ErrorCode,
        driver_manages: bool,
    ) -> DispatchOutcome:
        del driver_manages
        self._journal_advance(
            item,
            item.journal_state
            if item.journal_state in ("ISSUING", "ACK", "UNCERTAIN")
            else "ISSUING",
            "BLOCKED",
            {"reason": "manual_reconciliation_required", "outcome": "blocked"},
        )
        synced = self._sync_receipt_state(item.intent.action_id)
        state = synced if synced in ("BLOCKED", "UNCERTAIN", "ISSUING", "ACK") else "BLOCKED"
        receipt = self._receipt_for(
            item,
            state,
            result=result,
            effect=item.decision.effect.value if result is not None else "possible",
            evidence_ref=result.evidence_ref if result is not None else None,
        )
        return DispatchOutcome(
            receipt=receipt,
            result=result,
            needs_review=True,
            reason=reason,
            error_code=code.value,
        )

    # -- verification and reconciliation -----------------------------------
    def _checks_for_items(self, items: Sequence[_PreparedStep]) -> tuple[Check, ...]:
        out: list[Check] = []
        seen: set[tuple[Any, ...]] = set()
        for item in items:
            for check in (*item.template.after_checks, *item.intent.after):
                key = (
                    check.reader,
                    check.subject,
                    check.field,
                    check.op.value,
                    check.expected_slot,
                )
                if key in seen:
                    continue
                if is_image_only_check(check):
                    # Keep it so verification rejects it instead of silently dropping it.
                    out.append(check)
                    seen.add(key)
                    continue
                out.append(check)
                seen.add(key)
        return tuple(out)

    async def _verify_items(
        self,
        items: Sequence[_PreparedStep],
        *,
        not_before_ns: int,
        attempt_once: bool = False,
        navigation: bool = False,
    ) -> VerificationResult:
        checks = self._checks_for_items(items)
        if not checks:
            return VerificationResult(
                ok=False,
                state="unknown",
                reason="no_verification_checks",
                errors=("no_verification_checks",),
            )
        nav = navigation or any(item.template.navigation for item in items)
        deadline_ns = min(
            self.budget_guard.wall_deadline_ns,
            self._now_ns() + max(1, self.budget_guard.remaining_wall_ns()),
        )
        deadline_ns, deadline_reason = self._bounded_deadline(reason="verification_timeout")
        deadline_ns = min(
            deadline_ns,
            self.budget_guard.wall_deadline_ns,
            self._now_ns() + max(1, self.budget_guard.remaining_wall_ns()),
        )
        result = await verify_checks(
            checks,
            driver_for_check=self._driver_for_check_impl,
            task=self.task,
            registry=self.registry,
            clock=self.clock,
            controller=self.controller,
            deadline_reason=deadline_reason,
            not_before_ns=not_before_ns,
            deadline_ns=deadline_ns,
            wait_ns=self.verify_wait_ns,
            navigation=nav,
            navigation_predicate=self.navigation_predicate,
            attempt_once=attempt_once,
            sleep=self.sleep,
            event_bus=self.event_bus,
            event_kinds=DEFAULT_EVENT_KINDS,
            event_run_id=self.run_id,
            on_poll=lambda attempt: self._checkpoint("verify_poll"),
        )
        return result

    def _reviewed_orders_intermediate_evidence(self, item: _PreparedStep) -> tuple[str, str] | None:
        """Positive action evidence for reviewed orders search intermediates only.

        Final task checks remain mandatory at finish/commit verification.  This
        narrow path avoids polling an impossible final selection postcondition
        after an unrelated reviewed orders query fill or rendered search action;
        uncertain/refused/commit results never qualify.
        """
        operation = item.surface.operations.get(item.intent.target) or item.surface.operation
        if (
            self.task.profile != "orders.search"
            or item.intent.lane != Lane.BROWSER
            or operation is None
            or operation.id != "orders.search"
            or any(
                check.reader != "orders_reader" or check.subject != "orders:selection"
                for check in (*item.template.after_checks, *item.intent.after)
            )
        ):
            return None
        result = item.result
        if result is None or result.status != ResultStatus.OK or result.code != ErrorCode.OK:
            return None
        evidence_ref = result.evidence_ref
        if not isinstance(evidence_ref, str) or not is_resource_ref(evidence_ref):
            return None
        decision = item.decision
        if not getattr(decision, "allowed", False) or not getattr(
            decision, "registered_operation", False
        ):
            return None
        if (
            item.intent.op == StepOp.FILL
            and item.intent.effect == Effect.DRAFT
            and decision.effect == Effect.DRAFT
            and getattr(decision, "reversible", False) is True
            and result.effect == ResultEffect.CONFIRMED
            and evidence_ref == f"orders:field:search:{item.intent.action_id}"
        ):
            return evidence_ref, "ok_reviewed_orders_field_readback"
        if (
            item.intent.op == StepOp.CLICK
            and item.intent.effect == Effect.READ
            and decision.effect == Effect.READ
            and result.effect == ResultEffect.NONE
            and evidence_ref == f"orders:search:{item.intent.action_id}"
        ):
            return evidence_ref, "ok_read_action_with_driver_evidence"
        return None

    async def _verify_and_finalize(
        self,
        items: Sequence[_PreparedStep],
        outcomes: Sequence[DispatchOutcome],
    ) -> list[DispatchOutcome]:
        pending = [
            item
            for item in items
            if item.result is not None and item.result.status == ResultStatus.OK
        ]
        if not pending:
            return list(outcomes)
        dispatch_starts = [
            item.dispatch_started_ns for item in pending if item.dispatch_started_ns > 0
        ]
        not_before = max(dispatch_starts) if dispatch_starts else self._now_ns()
        any_write = any(item.decision.effect in (Effect.DRAFT, Effect.COMMIT) for item in pending)
        verify_started = self._now_ns()
        await self._checkpoint("verify_start")
        if self._stopped() or self.controller.epoch != pending[-1].intent.epoch:
            raise StepCancelled("stop_latched", post_dispatch=True)
        checks = self._checks_for_items(pending)
        if not checks:
            if any_write:
                finalized: list[DispatchOutcome] = []
                for item in pending:
                    finalized.append(
                        self._mark_review(
                            item,
                            result=item.result,
                            reason="verification_checks_missing",
                            code=ErrorCode.BLOCKED,
                            driver_manages=False,
                        )
                    )
                # preserve non-pending outcomes
                return _merge_outcomes(items, outcomes, pending, finalized)
            finalized = []
            for item in pending:
                read_evidence = (
                    item.result.evidence_ref if item.result is not None else None
                ) or self._safe_ref(item.intent.action_id, "read")
                evidence_read: str = read_evidence
                if not self._journal_advance(
                    item,
                    "ACK",
                    "VERIFIED",
                    {
                        "read_back": True,
                        "evidence_ref": evidence_read,
                        "code": "OK",
                        "effect": item.result.effect.value if item.result is not None else "none",
                        "outcome": "verified",
                    },
                ):
                    finalized.append(
                        self._mark_review(
                            item,
                            result=item.result,
                            reason="durable_verification_failed",
                            code=ErrorCode.UNCERTAIN,
                            driver_manages=False,
                        )
                    )
                    continue
                synced = self._sync_receipt_state(item.intent.action_id)
                state = synced if synced == "VERIFIED" else "VERIFIED"
                finalized.append(
                    DispatchOutcome(
                        receipt=self._receipt_for(
                            item,
                            state,
                            result=item.result,
                            effect=item.decision.effect.value,
                            evidence_ref=evidence_read,
                            check_ref=evidence_read,
                        ),
                        result=item.result,
                        reason="ok",
                        evidence_ref=evidence_read,
                    )
                )
                self.controller.reconcile_issued(item.intent.action_id, outcome="verified")
                self._publish("action_verified", {"action_id": item.intent.action_id})
            return _merge_outcomes(items, outcomes, pending, finalized)
        fast_pairs: list[tuple[_PreparedStep, tuple[str, str]]] = []
        for candidate in pending:
            recognized = self._reviewed_orders_intermediate_evidence(candidate)
            if recognized is None:
                fast_pairs = []
                break
            fast_pairs.append((candidate, recognized))
        if fast_pairs:
            fast_finalized: list[DispatchOutcome] = []
            for fast_item, (fast_ref, fast_reason) in fast_pairs:
                if not self._journal_advance(
                    fast_item,
                    "ACK",
                    "VERIFIED",
                    {
                        "read_back": True,
                        "evidence_ref": fast_ref,
                        "code": "OK",
                        "effect": (
                            fast_item.result.effect.value
                            if fast_item.result is not None
                            else "none"
                        ),
                        "outcome": "verified",
                    },
                ):
                    fast_finalized.append(
                        self._mark_review(
                            fast_item,
                            result=fast_item.result,
                            reason="durable_verification_failed",
                            code=ErrorCode.UNCERTAIN,
                            driver_manages=False,
                        )
                    )
                    continue
                synced = self._sync_receipt_state(fast_item.intent.action_id)
                state = "VERIFIED" if synced in (None, "VERIFIED") else str(synced)
                if state != "VERIFIED":
                    fast_finalized.append(
                        self._mark_review(
                            fast_item,
                            result=fast_item.result,
                            reason="durable_verification_failed",
                            code=ErrorCode.UNCERTAIN,
                            driver_manages=False,
                        )
                    )
                    continue
                fast_finalized.append(
                    DispatchOutcome(
                        receipt=self._receipt_for(
                            fast_item,
                            "VERIFIED",
                            result=fast_item.result,
                            effect=fast_item.decision.effect.value,
                            evidence_ref=fast_ref,
                            check_ref=fast_ref,
                        ),
                        result=fast_item.result,
                        reason=fast_reason,
                        evidence_ref=fast_ref,
                    )
                )
                self.controller.reconcile_issued(fast_item.intent.action_id, outcome="verified")
                self._publish("action_verified", {"action_id": fast_item.intent.action_id})
            return _merge_outcomes(items, outcomes, pending, fast_finalized)
        verification = await self._verify_items(
            pending,
            not_before_ns=not_before,
            navigation=any(item.template.navigation for item in pending),
        )
        _emit_timing(
            self.timings,
            Stage.VERIFY,
            verify_started,
            self._now_ns(),
            action_id=pending[-1].intent.action_id,
        )
        if verification.ok:
            evidence: str | None = (
                verification.evidence_refs[0] if verification.evidence_refs else None
            )
            finalized = []
            for item in pending:
                item_evidence: str = (
                    (item.result.evidence_ref if item.result is not None else None)
                    or evidence
                    or self._safe_ref(item.intent.action_id, "verify")
                )
                if not self._journal_advance(
                    item,
                    "ACK",
                    "VERIFIED",
                    {
                        "read_back": True,
                        "evidence_ref": item_evidence,
                        "code": "OK",
                        "effect": item.result.effect.value if item.result is not None else "none",
                        "outcome": "verified",
                    },
                ):
                    finalized.append(
                        self._mark_review(
                            item,
                            result=item.result,
                            reason="durable_verification_failed",
                            code=ErrorCode.UNCERTAIN,
                            driver_manages=False,
                        )
                    )
                    continue
                synced = self._sync_receipt_state(item.intent.action_id)
                state = "VERIFIED" if synced in (None, "VERIFIED") else str(synced)
                if state not in ("VERIFIED",):
                    finalized.append(
                        self._mark_review(
                            item,
                            result=item.result,
                            reason="durable_verification_failed",
                            code=ErrorCode.UNCERTAIN,
                            driver_manages=False,
                        )
                    )
                    continue
                finalized.append(
                    DispatchOutcome(
                        receipt=self._receipt_for(
                            item,
                            "VERIFIED",
                            result=item.result,
                            effect=item.decision.effect.value,
                            evidence_ref=item_evidence,
                            check_ref=item_evidence,
                        ),
                        result=item.result,
                        reason="ok",
                        evidence_ref=item_evidence,
                        verification=verification,
                    )
                )
                self.controller.reconcile_issued(item.intent.action_id, outcome="verified")
                self._publish("action_verified", {"action_id": item.intent.action_id})
            return _merge_outcomes(items, outcomes, pending, finalized)
        # Verification failed or timed out.  Never mark a write verified from
        # missing UI feedback; consequential writes require review.
        fail_ref = self._safe_ref(pending[-1].intent.action_id, "verifyfailed")
        finalized = []
        for item in pending:
            consequential = item.decision.effect == Effect.COMMIT
            if verification.state == "invalid":
                outcome = self._mark_review(
                    item,
                    result=item.result,
                    reason=verification.reason,
                    code=ErrorCode.BLOCKED,
                    driver_manages=False,
                )
                finalized.append(outcome)
                continue
            if consequential:
                outcome = self._mark_review(
                    item,
                    result=item.result,
                    reason="verification_failed",
                    code=ErrorCode.UNCERTAIN,
                    driver_manages=False,
                )
                finalized.append(replace(outcome, verification=verification, evidence_ref=fail_ref))
                continue
            if (
                item.decision.effect == Effect.READ
                and item.intent.effect == Effect.READ
                and verification.state != "fail"
                and item.result is not None
                and item.result.status == ResultStatus.OK
                and item.result.code == ErrorCode.OK
                and item.result.effect == ResultEffect.NONE
                and item.result.evidence_ref is not None
                and is_resource_ref(item.result.evidence_ref)
            ):
                # A pure READ action with positive, action-specific driver
                # evidence (for example a captured same-action search/paging
                # response) may proceed while the task-level postcondition is
                # still unknown.  Drafts/commits never enter this branch, and
                # no evidence ref is ever synthesized here: absent driver
                # evidence keeps the existing failed/review behavior.
                driver_evidence = item.result.evidence_ref
                if self._journal_advance(
                    item,
                    "ACK",
                    "VERIFIED",
                    {
                        "read_back": True,
                        "evidence_ref": driver_evidence,
                        "code": "OK",
                        "effect": ResultEffect.NONE.value,
                        "outcome": "verified",
                    },
                ):
                    synced = self._sync_receipt_state(item.intent.action_id)
                    state = "VERIFIED" if synced in (None, "VERIFIED") else str(synced)
                    if state == "VERIFIED":
                        finalized.append(
                            DispatchOutcome(
                                receipt=self._receipt_for(
                                    item,
                                    "VERIFIED",
                                    result=item.result,
                                    effect=item.decision.effect.value,
                                    evidence_ref=driver_evidence,
                                    check_ref=driver_evidence,
                                ),
                                result=item.result,
                                reason="ok_read_action_with_driver_evidence",
                                evidence_ref=driver_evidence,
                                verification=verification,
                            )
                        )
                        self.controller.reconcile_issued(item.intent.action_id, outcome="verified")
                        continue
            # Reversible draft or read-only action: terminal failed receipt with
            # the fresh failing read-back proof; the controller may replan once
            # before pausing.  Irreversible commits above always need review.
            evidence = fail_ref
            if verification.verdicts and verification.verdicts[-1].evidence_ref is not None:
                evidence = verification.verdicts[-1].evidence_ref or fail_ref
            if not self._journal_advance(
                item,
                "ACK",
                "FAILED",
                {
                    "read_back": True,
                    "evidence_ref": evidence,
                    "reason": "failed",
                    "code": ErrorCode.MISMATCH.value,
                    "effect": "none",
                    "outcome": "failed",
                },
            ):
                outcome = self._mark_review(
                    item,
                    result=item.result,
                    reason="durable_verification_failed",
                    code=ErrorCode.UNCERTAIN,
                    driver_manages=False,
                )
                finalized.append(outcome)
                continue
            if not _driver_manages_dispatch(item.driver):
                self.controller.reconcile_issued(item.intent.action_id, outcome="failed")
            finalized.append(
                DispatchOutcome(
                    receipt=self._receipt_for(
                        item,
                        "FAILED",
                        result=item.result,
                        effect=item.decision.effect.value,
                        evidence_ref=evidence,
                        check_ref=evidence,
                    ),
                    result=item.result,
                    reason=verification.reason,
                    verification=verification,
                    error_code=ErrorCode.MISMATCH.value,
                )
            )
        return _merge_outcomes(items, outcomes, pending, finalized)

    async def reconcile_item(
        self,
        item: _PreparedStep,
        outcome: DispatchOutcome,
    ) -> DispatchOutcome:
        """Reconcile an UNKNOWN/UNCERTAIN write without replaying it."""
        if self._stopped():
            return outcome
        result = outcome.result
        receipt_state = outcome.receipt.state
        # Driver-provided reconciliation (Toolkit owns its journal/attribution).
        driver_reconcile = getattr(item.driver, "reconcile", None)
        if callable(driver_reconcile) and self.journal is not None and item.journal_id is not None:
            try:
                raw = driver_reconcile(item.journal_id)
                value = await _awaited(raw)
            except StopRequested:
                raise
            except Exception:
                value = None
            if value is not None:
                proof = parse_reconcile_proof(value, expected_action_id=item.intent.action_id)
                durable_verified = False
                evidence_value: str | None = None
                if proof is not None and proof[0] == "verified":
                    candidate_evidence = proof[1]
                    try:
                        durable = self.journal.get_receipt(item.journal_id)
                    except JournalError:
                        durable = None
                    if (
                        durable is not None
                        and durable.id == item.intent.action_id
                        and durable.state == ActionState.VERIFIED
                        and durable.check_ref == candidate_evidence
                    ):
                        durable_verified = True
                        evidence_value = candidate_evidence
                if durable_verified and evidence_value is not None:
                    receipt = self._receipt_for(
                        item,
                        "VERIFIED",
                        result=result,
                        effect=item.decision.effect.value,
                        evidence_ref=evidence_value,
                        check_ref=evidence_value,
                    )
                    return replace(
                        outcome,
                        receipt=receipt,
                        uncertain=False,
                        needs_review=False,
                        reason="reconciled_complete",
                        evidence_ref=evidence_value,
                    )
                synced = self._sync_receipt_state(item.intent.action_id)
                state = (
                    synced
                    if synced in ("BLOCKED", "UNCERTAIN", "ACK", "ISSUING", "FAILED", "VERIFIED")
                    else "BLOCKED"
                )
                if state == "VERIFIED":
                    durable = None
                    with contextlib.suppress(JournalError):
                        durable = self.journal.get_receipt(item.journal_id)
                    if (
                        durable is not None
                        and durable.check_ref
                        and is_resource_ref(durable.check_ref)
                    ):
                        receipt = self._receipt_for(
                            item,
                            "VERIFIED",
                            result=result,
                            effect=item.decision.effect.value,
                            evidence_ref=durable.check_ref,
                            check_ref=durable.check_ref,
                        )
                        return replace(
                            outcome,
                            receipt=receipt,
                            uncertain=False,
                            needs_review=False,
                            reason="reconciled_complete",
                            evidence_ref=durable.check_ref,
                        )
                    state = "BLOCKED"
                receipt = self._receipt_for(
                    item,
                    state,
                    result=result,
                    effect=item.decision.effect.value,
                    evidence_ref=outcome.receipt.evidence_ref,
                )
                return replace(
                    outcome,
                    receipt=receipt,
                    needs_review=True,
                    reason="reconciliation_requires_review",
                )
            if self.driver_owns_journal:
                synced = self._sync_receipt_state(item.intent.action_id)
                state = (
                    synced
                    if synced in ("BLOCKED", "UNCERTAIN", "ACK", "ISSUING", "FAILED")
                    else "BLOCKED"
                )
                receipt = self._receipt_for(
                    item,
                    state,
                    result=result,
                    effect=item.decision.effect.value,
                    evidence_ref=outcome.receipt.evidence_ref,
                )
                return replace(
                    outcome,
                    receipt=receipt,
                    needs_review=True,
                    reason="reconciliation_requires_review",
                )
        if self.reconciler is not None and self.journal is not None and item.journal_id is not None:
            try:
                journal_receipt = self.journal.get_receipt(item.journal_id)
                raw = self.reconciler(item.intent, journal_receipt)
                value = await _awaited(raw)
            except StopRequested:
                raise
            except Exception:
                value = None
            verdict = parse_reconcile_proof(value, expected_action_id=item.intent.action_id)
            if verdict is not None:
                kind, evidence = verdict
                if kind == "verified" and isinstance(evidence, str) and is_resource_ref(evidence):
                    if self._journal_advance(
                        item,
                        receipt_state
                        if receipt_state in ("ISSUING", "ACK", "UNCERTAIN")
                        else "UNCERTAIN",
                        "VERIFIED",
                        {
                            "read_back": True,
                            "evidence_ref": evidence,
                            "code": "OK",
                            "effect": "confirmed",
                            "outcome": "verified",
                        },
                    ):
                        self.controller.reconcile_issued(item.intent.action_id, outcome="verified")
                        receipt = self._receipt_for(
                            item,
                            "VERIFIED",
                            result=result,
                            effect=item.decision.effect.value,
                            evidence_ref=evidence,
                            check_ref=evidence,
                        )
                        return replace(
                            outcome,
                            receipt=receipt,
                            uncertain=False,
                            needs_review=False,
                            reason="reconciled_complete",
                            evidence_ref=evidence,
                        )
                elif kind == "absent" and isinstance(evidence, str) and is_resource_ref(evidence):  # noqa: SIM102
                    if self._journal_advance(
                        item,
                        receipt_state
                        if receipt_state in ("ISSUING", "ACK", "UNCERTAIN")
                        else "UNCERTAIN",
                        "FAILED",
                        {
                            "read_back": True,
                            "evidence_ref": evidence,
                            "reason": "failed",
                            "code": "OK",
                            "effect": "none",
                            "outcome": "failed",
                        },
                    ):
                        self.controller.reconcile_issued(item.intent.action_id, outcome="failed")
                        receipt = self._receipt_for(
                            item,
                            "FAILED",
                            result=result,
                            effect="none",
                            evidence_ref=evidence,
                            check_ref=evidence,
                        )
                        return replace(
                            outcome,
                            receipt=receipt,
                            uncertain=False,
                            needs_review=True,
                            reason="reconciled_absent_no_replay",
                            evidence_ref=evidence,
                        )
        # Try independent trusted checks before giving up; a pass proves
        # completion, while a fail/unknown is never proof of absence.
        checks = self._checks_for_items([item])
        if checks and not any(is_image_only_check(check) for check in checks):
            verification = await self._verify_items(
                [item],
                not_before_ns=item.dispatch_started_ns or item.started_ns,
                attempt_once=True,
            )
            if verification.ok:
                verification_evidence: str | None = (
                    verification.evidence_refs[0] if verification.evidence_refs else None
                )
                if verification_evidence is not None and is_resource_ref(verification_evidence):  # noqa: SIM102
                    if self._journal_advance(
                        item,
                        receipt_state
                        if receipt_state in ("ISSUING", "ACK", "UNCERTAIN")
                        else "UNCERTAIN",
                        "VERIFIED",
                        {
                            "read_back": True,
                            "evidence_ref": verification_evidence,
                            "code": "OK",
                            "effect": "confirmed",
                            "outcome": "verified",
                        },
                    ):
                        self.controller.reconcile_issued(item.intent.action_id, outcome="verified")
                        receipt = self._receipt_for(
                            item,
                            "VERIFIED",
                            result=result,
                            effect=item.decision.effect.value,
                            evidence_ref=verification_evidence,
                            check_ref=verification_evidence,
                        )
                        return replace(
                            outcome,
                            receipt=receipt,
                            uncertain=False,
                            needs_review=False,
                            reason="reconciled_complete",
                            evidence_ref=verification_evidence,
                            verification=verification,
                        )
        # Cannot prove completion or absence -> durable review state, no replay.
        if self._owns_journal and item.journal_id is not None:
            self._journal_advance(
                item,
                receipt_state if receipt_state in ("ISSUING", "ACK", "UNCERTAIN") else "UNCERTAIN",
                "BLOCKED",
                {"reason": "manual_reconciliation_required", "outcome": "blocked"},
            )
        synced = self._sync_receipt_state(item.intent.action_id)
        state = synced if synced in ("BLOCKED", "UNCERTAIN", "ACK", "ISSUING") else "BLOCKED"
        receipt = self._receipt_for(
            item,
            state,
            result=result,
            effect=item.decision.effect.value,
            evidence_ref=outcome.receipt.evidence_ref,
        )
        return replace(
            outcome,
            receipt=receipt,
            uncertain=True,
            needs_review=True,
            reason="unknown_write_requires_review",
        )

    async def execute_batch(
        self,
        templates: Sequence[ExecutionTemplate],
        observation: Observation,
        *,
        allow_batch: bool = True,
    ) -> list[DispatchOutcome]:
        if not templates:
            return []
        self._require_active()
        self.budget_guard.check_wall(self.controller)
        prepared: list[_PreparedStep] = []
        # Validate and resolve the complete proposal before any dispatch.
        for template in templates:
            await self._checkpoint("validate_step")
            prepared.append(await self._prepare_step(template, observation))
        if len(prepared) > 1:
            if not allow_batch:
                for item in prepared:
                    self._invalidate_decision(item.intent.action_id)
                raise StepRefused("batch_not_allowed", code=ErrorCode.REFUSAL)
            surfaces = {
                (item.observation.lane, item.observation.surface, item.observation.revision)
                for item in prepared
            }
            if len(surfaces) != 1:
                for item in prepared:
                    self._invalidate_decision(item.intent.action_id)
                raise StepRefused("batch_surface_mismatch", code=ErrorCode.STALE)
            for item in prepared:
                if item.decision.effect == Effect.COMMIT or item.decision.requires_approval:
                    for other in prepared:
                        self._invalidate_decision(other.intent.action_id)
                    raise StepRefused("consequential_must_be_alone", code=ErrorCode.REFUSAL)
                if item.decision.effect not in (Effect.READ, Effect.DRAFT):
                    for other in prepared:
                        self._invalidate_decision(other.intent.action_id)
                    raise StepRefused("batch_operation_not_reversible", code=ErrorCode.REFUSAL)
        if len(prepared) > 1 and any(item.template.after_checks for item in prepared):
            # per-step after checks are allowed on batches; they are verified together
            pass
        outcomes: list[DispatchOutcome] = []
        pending_verify: list[_PreparedStep] = []
        pending_outcomes: list[DispatchOutcome] = []
        for index, item in enumerate(prepared):
            try:
                dispatch_outcome = await self._dispatch_prepared(item)
            except StepCancelled as exc:
                self._publish("run_cancelled", {"action_id": item.intent.action_id})
                cancelled_receipt = exc.receipt
                if cancelled_receipt is None:
                    if not item.dispatch_called and item.journal_state in ("PREPARED", "ISSUING"):
                        cancelled_receipt = self._finish_abandon(
                            item, reason="interrupted", code=ErrorCode.INTERRUPTED
                        )
                        if item.permit_consumed:
                            self.controller.reconcile_issued(
                                item.intent.action_id, outcome="not_dispatched"
                            )
                    elif item.dispatch_called:
                        if item.journal_state in ("ISSUING", "PREPARED"):
                            self._journal_advance(
                                item,
                                "ISSUING",
                                "UNCERTAIN",
                                {
                                    "reason": "interrupted",
                                    "code": ErrorCode.INTERRUPTED.value,
                                    "outcome": "uncertain",
                                },
                            )
                        synced = self._sync_receipt_state(item.intent.action_id)
                        state_value = (
                            synced
                            if synced
                            in ("ACK", "UNCERTAIN", "BLOCKED", "ISSUING", "FAILED", "VERIFIED")
                            else "UNCERTAIN"
                        )
                        cancelled_receipt = self._receipt_for(
                            item,
                            state_value,
                            result=item.result,
                            effect=item.decision.effect.value,
                            evidence_ref=item.result.evidence_ref
                            if item.result is not None
                            else None,
                        )
                    else:
                        cancelled_receipt = self._receipt_for(
                            item,
                            "FAILED",
                            effect="none",
                            evidence_ref=self._safe_ref(item.intent.action_id, "cancelled"),
                            check_ref=self._safe_ref(item.intent.action_id, "cancelled"),
                        )
                outcomes.append(
                    DispatchOutcome(
                        receipt=cancelled_receipt,
                        result=item.result,
                        cancelled=True,
                        uncertain=bool(
                            cancelled_receipt.state in ("UNCERTAIN", "BLOCKED", "ACK", "ISSUING")
                        ),
                        reason="stop_latched",
                        error_code=ErrorCode.INTERRUPTED.value,
                    )
                )
                # Drop remaining steps and invalidate their local bindings.
                for leftover in prepared[index + 1 :]:
                    self._invalidate_decision(leftover.intent.action_id)
                raise StepCancelled(
                    "stop_latched",
                    post_dispatch=exc.post_dispatch,
                    receipt=cancelled_receipt,
                ) from exc
            except StepRefused as exc:
                for leftover in prepared[index:]:
                    self._invalidate_decision(leftover.intent.action_id)
                if pending_verify:
                    # The earlier step was acknowledged; verify it honestly and
                    # return both receipts instead of leaving ACK unresolved.
                    verified_outcomes = await self._verify_and_finalize(pending_verify, outcomes)
                    refusal_receipt = self._receipt_for(
                        item,
                        "FAILED",
                        effect="none",
                        evidence_ref=self._safe_ref(item.intent.action_id, "refused"),
                        check_ref=self._safe_ref(item.intent.action_id, "refused"),
                    )
                    verified_outcomes.append(
                        DispatchOutcome(
                            receipt=refusal_receipt,
                            result=None,
                            reason=exc.reason,
                            error_code=exc.code.value,
                            needs_review=False,
                        )
                    )
                    return verified_outcomes
                raise
            outcomes.append(dispatch_outcome)
            if dispatch_outcome.cancelled:
                for leftover in prepared[index + 1 :]:
                    self._invalidate_decision(leftover.intent.action_id)
                return outcomes
            if dispatch_outcome.uncertain or dispatch_outcome.needs_review:
                # An unknown effect stops the batch; no later step and no replay.
                if dispatch_outcome.uncertain and not dispatch_outcome.cancelled:
                    reconciled = await self.reconcile_item(item, dispatch_outcome)
                    outcomes[-1] = reconciled
                for leftover in prepared[index + 1 :]:
                    self._invalidate_decision(leftover.intent.action_id)
                return outcomes
            if dispatch_outcome.result is None or dispatch_outcome.result.status != ResultStatus.OK:
                for leftover in prepared[index + 1 :]:
                    self._invalidate_decision(leftover.intent.action_id)
                return outcomes
            pending_verify.append(item)
            pending_outcomes.append(dispatch_outcome)
            if index + 1 < len(prepared):
                # Recheck that the observation/surface and grant are still current.
                self._require_active()
                self.budget_guard.check_wall(self.controller)
                if not self._check_grant(item.observation):
                    for leftover in prepared[index + 1 :]:
                        self._invalidate_decision(leftover.intent.action_id)
                    raise StepRefused("grant_revoked", code=ErrorCode.REFUSAL)
                has_obs_state = hasattr(item.driver, "last_observation") or hasattr(
                    item.driver, "_current_observation"
                )
                if has_obs_state:
                    current = getattr(item.driver, "last_observation", None)
                    if current is None:
                        current = getattr(item.driver, "_current_observation", None)
                    if not isinstance(current, Observation) or (
                        current.id != item.observation.id
                        or current.revision != item.observation.revision
                        or current.surface != item.observation.surface
                    ):
                        for leftover in prepared[index + 1 :]:
                            self._invalidate_decision(leftover.intent.action_id)
                        self._publish("batch_aborted", {"reason": "observation_changed"})
                        break
        if not pending_verify:
            return outcomes
        try:
            finalized = await self._verify_and_finalize(pending_verify, outcomes)
        except (
            StepCancelled,
            DeadlineExceeded,
            RunWallLimitExceeded,
            BudgetExceeded,
            StopRequested,
        ) as exc:
            cancelled_outcomes: list[DispatchOutcome] = []
            pending_by_id = {item.intent.action_id: item for item in pending_verify}
            replaced: set[str] = set()
            for outcome in outcomes:
                item_for_outcome = pending_by_id.get(outcome.receipt.action_id)
                if item_for_outcome is not None and outcome.receipt.action_id not in replaced:
                    synced = self._sync_receipt_state(item_for_outcome.intent.action_id)
                    state_value = (
                        synced
                        if synced
                        in ("ACK", "UNCERTAIN", "BLOCKED", "ISSUING", "FAILED", "VERIFIED")
                        else outcome.receipt.state
                    )
                    cancelled_outcomes.append(
                        DispatchOutcome(
                            receipt=self._receipt_for(
                                item_for_outcome,
                                state_value,
                                result=item_for_outcome.result,
                                effect=item_for_outcome.decision.effect.value,
                                evidence_ref=(
                                    item_for_outcome.result.evidence_ref
                                    if item_for_outcome.result is not None
                                    else None
                                ),
                            ),
                            result=item_for_outcome.result,
                            cancelled=True,
                            uncertain=state_value in ("ACK", "UNCERTAIN", "BLOCKED", "ISSUING"),
                            reason="stop_latched",
                            error_code=ErrorCode.INTERRUPTED.value,
                        )
                    )
                    replaced.add(outcome.receipt.action_id)
                else:
                    cancelled_outcomes.append(outcome)
            del exc
            return cancelled_outcomes
        return finalized

    async def execute_one(
        self,
        template: ExecutionTemplate | Step,
        observation: Observation,
    ) -> Receipt:
        if isinstance(template, Step):
            template = ExecutionTemplate(step=template)
        if not isinstance(template, ExecutionTemplate):
            raise ContractError("execute_one requires an ExecutionTemplate or Step")
        try:
            outcomes = await self.execute_batch([template], observation)
        except StepRefused as exc:
            self._invalidate_decision("")
            action_id = _stable_action_id(self.run_id, template.step)
            receipt = Receipt(
                action_id=action_id,
                run_id=self.run_id,
                seq=self._next_seq(),
                step_index=template.step_index,
                op=template.step.op.value,
                lane=observation.lane.value,
                target_ref=template.step.target,
                state="FAILED",
                result_status="refused",
                result_code=exc.code.value,
                effect="none",
                check_ref=self._safe_ref(action_id, "refused"),
                started_ns=self._now_ns(),
                ended_ns=self._now_ns(),
            )
            return receipt
        except StepCancelled as exc:
            if exc.receipt is not None:
                return exc.receipt
            action_id = _stable_action_id(self.run_id, template.step)
            return Receipt(
                action_id=action_id,
                run_id=self.run_id,
                seq=self._next_seq(),
                step_index=template.step_index,
                op=template.step.op.value,
                lane=observation.lane.value,
                target_ref=template.step.target,
                state="FAILED",
                result_status="refused",
                result_code=ErrorCode.INTERRUPTED.value,
                effect="none",
                check_ref=self._safe_ref(action_id, "aborted"),
                started_ns=self._now_ns(),
                ended_ns=self._now_ns(),
            )
        if not outcomes:
            return Receipt(
                action_id=_stable_action_id(self.run_id, template.step),
                run_id=self.run_id,
                seq=self._next_seq(),
                step_index=template.step_index,
                op=template.step.op.value,
                lane=observation.lane.value,
                target_ref=template.step.target,
                state="FAILED",
                result_status=None,
                result_code=ErrorCode.REFUSAL.value,
                effect="none",
                started_ns=self._now_ns(),
                ended_ns=self._now_ns(),
            )
        return outcomes[0].receipt


def sha256_intent(intent: Intent) -> str:
    """Safe local intent digest (no bindings persisted)."""
    material = {
        "action_id": intent.action_id,
        "run_id": intent.run_id,
        "epoch": intent.epoch,
        "lane": intent.lane.value,
        "op": intent.op.value,
        "target": intent.target,
        "scope_id": intent.scope_id,
        "revision": intent.revision,
        "effect": intent.effect.value,
    }
    return hashlib.sha256(repr(sorted(material.items())).encode("utf-8")).hexdigest()[:32]


def _stable_action_id(run_id: str, step: Step) -> str:
    digest = hashlib.sha256(f"{run_id}:{step.model_dump_json()}".encode()).hexdigest()
    return f"{digest[0:8]}-{digest[8:12]}-4{digest[13:16]}-8{digest[17:20]}-{digest[20:32]}"


def _driver_manages_dispatch(driver: Any) -> bool:
    return (
        callable(getattr(driver, "policy_surface", None))
        and isinstance(getattr(driver, "controller", None), StopController)
        and isinstance(getattr(driver, "authority", None), PermitAuthority)
    )


def _parse_reconcile_value(
    value: Any, *, expected_action_id: str | None = None
) -> tuple[str, str] | None:
    return parse_reconcile_proof(value, expected_action_id=expected_action_id)


def _merge_outcomes(
    items: Sequence[_PreparedStep],
    outcomes: Sequence[DispatchOutcome],
    pending: Sequence[_PreparedStep],
    finalized: Sequence[DispatchOutcome],
) -> list[DispatchOutcome]:
    by_action = {outcome.receipt.action_id: outcome for outcome in finalized}
    pending_ids = {item.intent.action_id for item in pending}
    merged: list[DispatchOutcome] = []
    seen: set[str] = set()
    for outcome in outcomes:
        action_id = outcome.receipt.action_id
        if action_id in pending_ids and action_id in by_action:
            merged.append(by_action[action_id])
            seen.add(action_id)
        elif action_id not in seen:
            merged.append(outcome)
            seen.add(action_id)
    for item in pending:
        action_id = item.intent.action_id
        if action_id in by_action and action_id not in seen:
            merged.append(by_action[action_id])
            seen.add(action_id)
    return merged


_CURRENT_EXECUTOR: Any = None


def current_executor() -> Executor | None:
    return cast(Executor | None, _CURRENT_EXECUTOR)


def set_current_executor(executor: Executor | None) -> Any:
    global _CURRENT_EXECUTOR
    previous = _CURRENT_EXECUTOR
    _CURRENT_EXECUTOR = executor
    return previous


async def execute_one(
    template: ExecutionTemplate | Step,
    observation: Observation,
    *,
    executor: Executor | None = None,
    task: Task | None = None,
    ports: Any | None = None,
    stop: Any | None = None,
) -> Receipt:
    """Execute and verify one template against the current observation."""
    active = executor
    if active is None:
        active = current_executor()
    if active is None:
        if task is None or ports is None:
            raise ContractError("execute_one requires an active controller executor or task/ports")
        from .controller import build_executor

        active = await build_executor(task, ports, stop)
    return await active.execute_one(template, observation)
