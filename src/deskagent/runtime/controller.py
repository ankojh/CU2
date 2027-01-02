"""Unified cancellable controller: one writer, all lanes, verified outcomes.

``run(task, ports, stop) -> RunReport`` owns the per-user session lease,
reconciles unresolved receipts before mutation, routes between direct typed
operations, explicit/reviewed skills and the single planner, and returns a
safe terminal report (VERIFIED, BLOCKED, CANCELLED, NEEDS_REVIEW, FAILED).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from ..contracts.actions import (
    ACT_OPS,
    Effect,
    Intent,
    Proposal,
    Result,
    ResultEffect,
    ResultStatus,
    Step,
    StepOp,
)
from ..contracts.errors import (
    ContractError,
    DeskAgentError,
    ErrorCode,
    StaleObservationError,
    StopRequested,
    UnavailableError,
)
from ..contracts.ports import Clock, Driver
from ..contracts.types import (
    Check,
    Frame,
    Lane,
    Observation,
    Scope,
    SlotKind,
    SlotOrigin,
    Task,
    Verdict,
    is_resource_ref,
    new_uuid4,
)
from ..knowledge import (
    MAX_STEP_TIMEOUT_MS,
    ExplicitSkillCommand,
    SkillExecutor,
    SkillRuntimeContext,
)
from ..knowledge import RunStatus as SkillRunStatus
from ..knowledge.compile import RemainingGoal, SkillRunResult
from ..knowledge.match import KnowledgeMatcher, MatchContext
from ..knowledge.registry import KnowledgeRegistry
from ..planner import PlannerContext, PlannerPausedError, PlannerRefusalError
from ..planner.anthropic_client import (
    PlannerClosedError,
    PlannerCredentialError,
    PlannerProviderError,
)
from ..planner.context import (
    PlannerContextError,
    PreviousFailure,
    ReceiptSummary,
    validate_proposal_against_context,
)
from ..planner.usage import PlannerBudgetError
from ..safety.permit import (
    PermitAuthority,
)
from ..safety.policy import PolicyProfile, load_profile
from ..safety.redact import SafeObservation, mask_text, redact
from ..safety.stop import StopController, StopReason
from ..state import JournalError
from ..state.budget import BudgetCaps, BudgetExceeded, BudgetTracker
from ..state.metrics import Stage, StageTiming, TimingRecorder
from ..state.receipts import ActionState, Journal
from ..state.receipts import Receipt as JournalReceipt
from .executor import (
    BudgetGuard,
    DispatchOutcome,
    ExecutionTemplate,
    Executor,
    Receipt,
    RunWallLimitExceeded,
    StepCancelled,
    StepRefused,
    set_current_executor,
    wait_issued_dispatch,
)
from .lease import SessionLease, SessionLeaseError, SessionLockedError, acquire_session_lock
from .recover import Issue, recover_with_report
from .verify import (
    NAVIGATION_WAIT_NS,
    VERIFY_WAIT_NS,
    BoundedEventBus,
    DeadlineExceeded,
    VerificationResult,
    _as_coro,
    defer_call,
    is_image_only_check,
    run_bounded,
    validate_check,
    verify_checks,
)

__all__ = [
    "CompositeRegistry",
    "RunReport",
    "RuntimePorts",
    "TerminalStatus",
    "run",
]


class TerminalStatus(StrEnum):
    VERIFIED = "VERIFIED"
    BLOCKED = "BLOCKED"
    CANCELLED = "CANCELLED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    FAILED = "FAILED"


class _ConfigError(DeskAgentError):
    code = ErrorCode.INVALID


class _ControllerClock:
    def __init__(self, controller: StopController) -> None:
        self._controller = controller

    def now_ns(self) -> int:
        return self._controller.now_ns()


class _TokenStopController(StopController):
    """StopController backed by an external cooperative StopToken as well."""

    def __init__(self, token: Any, *, clock: Clock | None = None) -> None:
        epoch = getattr(token, "epoch", 0)
        super().__init__(epoch=epoch if type(epoch) is int and epoch >= 0 else 0, clock=clock)
        self._external_token = token

    def require_active(self, epoch: int | None = None) -> None:
        super().require_active(epoch)
        try:
            self._external_token.check(epoch if epoch is not None else self.epoch)
        except TypeError:
            self._external_token.check(self.epoch)
        except StopRequested:
            self.trip(StopReason.OTHER)
            raise


@dataclass(frozen=True)
class RunReport:
    """Safe terminal report for one controller run."""

    run_id: str
    task_id: str
    status: TerminalStatus
    reason: str
    evidence_refs: tuple[str, ...] = ()
    receipts: tuple[Receipt, ...] = ()
    verdicts: tuple[Verdict, ...] = ()
    cost_micro_usd: int = 0
    confirmed_cost_micro_usd: int = 0
    estimated_cost_micro_usd: int = 0
    provider_requests: int = 0
    primitives: int = 0
    active_ns: int = 0
    wall_ns: int = 0
    timings: tuple[StageTiming, ...] = ()
    timings_ns: Mapping[str, int] = field(default_factory=dict)
    planner_calls: int = 0
    dispatches: int = 0
    noop: bool = False
    outstanding_actions: tuple[str, ...] = ()
    clarification: str | None = None
    skill: str | None = None
    issues: tuple[Issue, ...] = ()
    guard_trace: tuple[str, ...] = ()
    remaining_goal: RemainingGoal | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "task_id": self.task_id,
            "status": self.status.value,
            "reason": self.reason,
            "evidence_refs": list(self.evidence_refs),
            "receipts": [receipt.to_dict() for receipt in self.receipts],
            "verdicts": [
                {
                    "state": verdict.state.value,
                    "check_id": verdict.check_id,
                    "evidence_ref": verdict.evidence_ref,
                    "observed_ns": verdict.observed_ns,
                }
                for verdict in self.verdicts
            ],
            "cost_micro_usd": self.cost_micro_usd,
            "confirmed_cost_micro_usd": self.confirmed_cost_micro_usd,
            "estimated_cost_micro_usd": self.estimated_cost_micro_usd,
            "provider_requests": self.provider_requests,
            "primitives": self.primitives,
            "active_ns": self.active_ns,
            "wall_ns": self.wall_ns,
            "timings_ns": dict(self.timings_ns),
            "planner_calls": self.planner_calls,
            "dispatches": self.dispatches,
            "noop": self.noop,
            "outstanding_actions": list(self.outstanding_actions),
            "clarification": self.clarification,
            "skill": self.skill,
            "issues": [issue.to_dict() for issue in self.issues],
            "guard_trace": list(self.guard_trace),
            "remaining_goal": (
                None if self.remaining_goal is None else self.remaining_goal.to_dict()
            ),
        }


@dataclass
class RuntimePorts:
    """Ports and trusted configuration supplied to :func:`run`."""

    scope: Scope
    driver: Any
    registry: Any | None = None
    journal: Journal | None = None
    planner: Any | None = None
    planner_factory: Callable[..., Any] | None = None
    planner_uses_journal_budget: bool | None = None
    clock: Clock | None = None
    controller: StopController | None = None
    authority: PermitAuthority | None = None
    knowledge: KnowledgeRegistry | None = None
    skill_runtime: SkillRuntimeContext | None = None
    explicit_skill: ExplicitSkillCommand | None = None
    capture: Any | None = None
    capture_tags: tuple[str, ...] = ()
    direct_step: Step | None = None
    direct_steps: Sequence[Step] | None = None
    lane_drivers: Mapping[Lane | str, Any] | None = None
    skill_driver: Callable[[str], Any] | None = None
    readers: Mapping[str, Any] | None = None
    surface_provider: Callable[[Intent, Observation, Task], Any] | None = None
    frame_provider: Callable[[Observation], Frame | None] | None = None
    safe_observation_provider: Callable[[Observation, Scope], SafeObservation] | None = None
    approval_provider: Callable[[Intent, Any], Any] | None = None
    confirmation_provider: Callable[[Intent, Any, Any], Any] | None = None
    grant_provider: Callable[[Task, Observation | None], Any] | None = None
    predispatch_check: Callable[[Intent, Observation, Task], Any] | None = None
    reconciler: Callable[..., Any] | None = None
    recovery_reconciler: Callable[[JournalReceipt], Any] | None = None
    reconcilers: Mapping[str, Callable[[JournalReceipt], Any]] | None = None
    skill_reconciler: Callable[[SkillRunResult, Any], Any] | None = None
    capabilities_check: Callable[[Task, Scope, Any], Any] | None = None
    profile_check: Callable[[Task], Any] | None = None
    navigation_predicate: Callable[[Check], bool] | None = None
    event_bus: BoundedEventBus | None = None
    sleep: Callable[[float], Awaitable[None]] | None = None
    lease_path: str | Path | None = None
    lease: SessionLease | None = None
    budget: BudgetTracker | None = None
    budget_caps: BudgetCaps | None = None
    max_cycles: int = 16
    verify_wait_ns: int | None = None
    navigation_wait_ns: int | None = None
    approval_timeout_ns: int = 30_000_000_000
    hard_wall_ns: int = 600_000_000_000
    checkpoint: Callable[[str], Any] | None = None
    run_id: str | None = None


class CompositeRegistry:
    """Read-only union of local registries in deterministic lane order."""

    def __init__(self, registries: Sequence[Any]) -> None:
        unique: list[Any] = []
        for registry in registries:
            if registry is None:
                continue
            if any(registry is existing for existing in unique):
                continue
            unique.append(registry)
        self._registries = tuple(unique)

    @property
    def registries(self) -> tuple[Any, ...]:
        return self._registries

    def get_operation(self, operation_id: str) -> Any:
        for registry in self._registries:
            getter = getattr(registry, "get_operation", None)
            if not callable(getter):
                continue
            spec = getter(operation_id)
            if spec is not None:
                return spec
        return None

    def get_skill(self, skill_id: str) -> Any:
        for registry in self._registries:
            getter = getattr(registry, "get_skill", None)
            if not callable(getter):
                continue
            spec = getter(skill_id)
            if spec is not None:
                return spec
        return None

    def get_reader(self, reader_id: str) -> Any:
        for registry in self._registries:
            getter = getattr(registry, "get_reader", None)
            if not callable(getter):
                continue
            spec = getter(reader_id)
            if spec is not None:
                return spec
        return None

    def has_field(self, field_id: str) -> bool:
        for registry in self._registries:
            checker = getattr(registry, "has_field", None)
            if callable(checker) and checker(field_id):
                return True
        return False


def _driver_getattr(driver: Any, name: str) -> Any:
    if isinstance(driver, Mapping):
        return driver.get(name)
    return getattr(driver, name, None)


def _driver_registry(driver: Any) -> Any:
    return _driver_getattr(driver, "registry")


def _ordered_drivers(ports: RuntimePorts) -> list[Any]:
    ordered: list[Any] = []
    seen: list[int] = []
    lane_drivers = getattr(ports, "lane_drivers", None) or {}
    normalized: dict[Lane, Any] = {}
    if isinstance(lane_drivers, Mapping):
        for key, value in lane_drivers.items():
            lane_value: Lane | None = None
            if isinstance(key, Lane):
                lane_value = key
            elif isinstance(key, str):
                with contextlib.suppress(ValueError):
                    lane_value = Lane(key)
            if lane_value is not None and value is not None:
                normalized[lane_value] = value
    for lane in (Lane.TOOL, Lane.BROWSER, Lane.DESKTOP):
        driver = normalized.get(lane)
        if driver is not None and id(driver) not in seen:
            seen.append(id(driver))
            ordered.append(driver)
    primary = getattr(ports, "driver", None)
    if primary is not None and id(primary) not in seen:
        seen.append(id(primary))
        ordered.append(primary)
    return ordered


def _primary_driver(ports: RuntimePorts) -> Any:
    driver = getattr(ports, "driver", None)
    if driver is None:
        raise _ConfigError("ports.driver is required")
    return driver


def _resolve_registry(ports: RuntimePorts, drivers: Sequence[Any]) -> CompositeRegistry | None:
    registries: list[Any] = []
    explicit = getattr(ports, "registry", None)
    if explicit is not None:
        registries.append(explicit)
    for driver in drivers:
        reg = _driver_registry(driver)
        if reg is not None:
            registries.append(reg)
    readers = getattr(ports, "readers", None)
    if isinstance(readers, Mapping):
        for driver in readers.values():
            if driver is None:
                continue
            reg = _driver_registry(driver)
            if reg is not None:
                registries.append(reg)
    if not registries:
        return None
    return CompositeRegistry(registries)


def _resolve_journal(ports: RuntimePorts, drivers: Sequence[Any]) -> tuple[Journal | None, bool]:
    explicit = getattr(ports, "journal", None)
    if explicit is not None and not isinstance(explicit, Journal):
        raise _ConfigError("ports.journal must be a ticket-04 Journal")
    driver_journals: list[Journal] = []
    for driver in drivers:
        candidate = _driver_getattr(driver, "journal")
        if isinstance(candidate, Journal) and all(
            candidate is not item for item in driver_journals
        ):
            driver_journals.append(candidate)
    if len(driver_journals) > 1:
        raise _ConfigError("only one journal owner may be configured across lanes")
    driver_journal = driver_journals[0] if driver_journals else None
    if explicit is not None and driver_journal is not None and explicit is not driver_journal:
        raise _ConfigError("only one receipt writer may be configured")
    if driver_journal is not None:
        if isinstance(explicit, Journal) and explicit is not driver_journal:
            raise _ConfigError("only one receipt writer may be configured")
        return driver_journal, True
    return explicit, False


def _has_clock(value: Any) -> bool:
    return value is not None and callable(getattr(value, "now_ns", None))


def _resolve_clock_controller_authority(
    ports: RuntimePorts,
    driver: Any,
    stop: Any,
) -> tuple[Clock, StopController, PermitAuthority, bool]:
    driver_controller = _driver_getattr(driver, "controller")
    ports_controller = getattr(ports, "controller", None)
    controller: StopController | None
    if isinstance(stop, StopController):
        controller = stop
    elif isinstance(driver_controller, StopController):
        controller = driver_controller
    elif isinstance(ports_controller, StopController):
        controller = ports_controller
    else:
        controller = None
    explicit_clock = getattr(ports, "clock", None)
    clock: Clock | None = None
    if _has_clock(explicit_clock):
        clock = cast(Clock, explicit_clock)
    elif controller is not None:
        clock = _ControllerClock(controller)
    elif _has_clock(_driver_getattr(driver, "clock")):
        clock = cast(Clock, _driver_getattr(driver, "clock"))
    elif _has_clock(_driver_getattr(driver, "_clock")):
        clock = cast(Clock, _driver_getattr(driver, "_clock"))
    external_token = stop if stop is not None and not isinstance(stop, StopController) else None
    if (
        isinstance(stop, StopController)
        and isinstance(driver_controller, StopController)
        and driver_controller is not stop
    ):
        raise _ConfigError("stop controller must be the concrete driver's controller")
    if external_token is not None:
        if controller is None:
            controller = _TokenStopController(external_token, clock=clock)
        elif isinstance(controller, StopController) and controller is not driver_controller:
            # The run checks the external token at checkpoints; drivers still use
            # their own shared StopController.
            pass
    if controller is None:
        if external_token is not None:
            controller = _TokenStopController(external_token, clock=clock)
        else:
            controller = StopController(clock=clock)
    if clock is None:
        clock = _ControllerClock(controller)
    driver_authority = _driver_getattr(driver, "authority")
    ports_authority = getattr(ports, "authority", None)
    authority: PermitAuthority | None = None
    if isinstance(driver_authority, PermitAuthority):
        if driver_authority.controller is not controller:
            raise _ConfigError("driver authority belongs to another controller")
        authority = driver_authority
    if isinstance(ports_authority, PermitAuthority):
        if ports_authority.controller is not controller:
            raise _ConfigError("authority belongs to another controller")
        if authority is not None and ports_authority is not authority:
            raise _ConfigError("only one permit authority may be configured")
        authority = ports_authority
    if authority is None:
        authority = PermitAuthority(controller, clock=clock)
    return clock, controller, authority, isinstance(driver_controller, StopController)


def _profile_matches_task(ports: RuntimePorts, driver: Any, task: Task) -> bool:
    if getattr(ports, "profile_check", None) is not None:
        try:
            profile_check = cast(Callable[[Task], Any], ports.profile_check)
            check = profile_check(task)
            if inspect.isawaitable(check):
                # async profile checks are handled by run; synchronous call path
                close = getattr(check, "close", None)
                if callable(close):
                    close()
                return True
            return bool(check)
        except Exception:
            return False
    candidates: list[Any] = []
    policy_profile = _driver_getattr(driver, "policy_profile")
    if isinstance(policy_profile, PolicyProfile):
        candidates.append(policy_profile)
    elif isinstance(policy_profile, (str, Path)):
        with contextlib.suppress(Exception):
            candidates.append(load_profile(policy_profile))
    profile_obj = _driver_getattr(driver, "profile")
    nested = getattr(profile_obj, "policy", None)
    if isinstance(nested, PolicyProfile):
        candidates.append(nested)
    if not candidates:
        with contextlib.suppress(Exception):
            candidates.append(load_profile())
    if not candidates:
        return True
    return any(
        task.profile == profile.id or task.profile in profile.aliases for profile in candidates
    )


def _ordered_allowed_operations(
    ports: RuntimePorts, task: Task, drivers: Sequence[Any]
) -> tuple[str, ...]:
    """Expose allowed operations ordered tool, browser, native desktop."""
    lane_order = (Lane.TOOL, Lane.BROWSER, Lane.DESKTOP)
    lane_drivers = getattr(ports, "lane_drivers", None) or {}
    drivers_by_lane: dict[Lane, Any] = {}
    if isinstance(lane_drivers, Mapping):
        for key, value in lane_drivers.items():
            if isinstance(key, Lane):
                drivers_by_lane[key] = value
            elif isinstance(key, str):
                with contextlib.suppress(ValueError):
                    drivers_by_lane[Lane(key)] = value
    output: list[str] = []
    wanted = list(task.allow)

    def _add_registry_ops(driver: Any, *, allowed_only: bool) -> None:
        reg = _driver_registry(driver)
        if reg is None:
            return
        ids: list[str] = []
        op_ids = getattr(reg, "operation_ids", None)
        if isinstance(op_ids, (tuple, list)):
            ids = [str(item) for item in op_ids]
        else:
            operations = getattr(reg, "operations", None)
            if isinstance(operations, Mapping):
                ids = [str(item) for item in operations]
            else:
                operations_map = getattr(reg, "_operations", None)
                if isinstance(operations_map, Mapping):
                    ids = [str(item) for item in operations_map]
        for item in ids:
            if allowed_only and item not in wanted:
                continue
            if item not in output:
                output.append(item)

    for lane in lane_order:
        driver = drivers_by_lane.get(lane)
        if driver is not None:
            _add_registry_ops(driver, allowed_only=bool(wanted))
    if not output:
        for item in wanted:
            if item not in output:
                output.append(item)
    return tuple(output)


def _make_budget_guard(
    ports: RuntimePorts,
    clock: Clock,
    tracker: BudgetTracker,
    run_id: str,
    task: Task,
) -> BudgetGuard:
    caps = tracker.caps
    active_ns = min(caps.max_active_ns, max(1, task.deadline_ms) * 1_000_000)
    hard_wall = int(getattr(ports, "hard_wall_ns", 600_000_000_000))
    if hard_wall <= 0:
        hard_wall = 600_000_000_000
    return BudgetGuard(
        clock=clock,
        tracker=tracker,
        run_id=run_id,
        active_budget_ns=active_ns,
        wall_budget_ns=hard_wall,
    )


def _safe_reason(value: Any, default: str = "error") -> str:
    text = str(value or "").strip().lower()
    cleaned = []
    for char in text[:64]:
        if char.isalnum() or char in "_.-":
            cleaned.append(char)
        else:
            cleaned.append("_")
    result = "".join(cleaned).strip("_.-")
    return result or default


def _dedupe_evidence(values: Sequence[str | None]) -> tuple[str, ...]:
    out: list[str] = []
    for value in values:
        if value is None or not isinstance(value, str) or not is_resource_ref(value):
            continue
        if value not in out:
            out.append(value)
    return tuple(out)


def _receipt_summaries(receipts: Sequence[Receipt]) -> tuple[ReceiptSummary, ...]:
    summaries: list[ReceiptSummary] = []
    for receipt in receipts[-3:]:
        state = (
            receipt.state
            if receipt.state
            in {
                "PREPARED",
                "ISSUING",
                "ACK",
                "UNCERTAIN",
                "VERIFIED",
                "FAILED",
                "BLOCKED",
            }
            else "FAILED"
        )
        check_ref = (
            receipt.check_ref if receipt.check_ref and is_resource_ref(receipt.check_ref) else None
        )
        try:
            summaries.append(
                ReceiptSummary(
                    seq=max(0, receipt.seq),
                    op=receipt.op,
                    lane=receipt.lane,
                    target_ref=receipt.target_ref,
                    state=state,
                    check_ref=check_ref,
                )
            )
        except Exception:
            continue
    return tuple(summaries)


@dataclass(frozen=True)
class _VerifiedEffect:
    """Verified effect identity used to prevent replaying completed steps."""

    op: str
    target: str
    role: str | None = None
    label: str | None = None


@dataclass
class _RunState:
    task: Task
    scope: Scope
    ports: RuntimePorts
    clock: Clock
    controller: StopController
    authority: PermitAuthority
    journal: Journal | None
    driver_owns_journal: bool
    registry: CompositeRegistry | None
    drivers: tuple[Any, ...]
    primary: Any
    run_id: str
    executor: Executor
    guard: BudgetGuard
    timings: TimingRecorder
    receipts: list[Receipt] = field(default_factory=list)
    verdicts: list[Verdict] = field(default_factory=list)
    guard_trace: list[str] = field(default_factory=list)
    planner_calls: int = 0
    dispatches: int = 0
    last_dispatch_started_ns: int = 0
    max_cycles: int = 16
    previous_failure: PreviousFailure | None = None
    repair_trigger: str | None = None
    finish_repair_used: bool = False
    repeat_failures: dict[tuple[str, str, str, str], int] = field(default_factory=dict)
    offered_skills: list[Any] = field(default_factory=list)
    remaining_goal: RemainingGoal | None = None
    disabled_skill_digests: set[str] = field(default_factory=set)
    verified_effects: list[_VerifiedEffect] = field(default_factory=list)
    terminal_status: TerminalStatus | None = None
    terminal_code: str | None = None
    terminal_run_state: str | None = None
    wall_expired: bool = False
    budget_expired: bool = False
    skill_wait_error: str | None = None
    skill_wait_credit_ns: int = 0
    capture_entry_signature: str | None = None
    capture_steps: list[dict[str, Any]] = field(default_factory=list)
    capture_emitted: bool = False
    capture_human_correction: bool = False
    capture_ineligible_reason: str | None = None
    capture_expected_steps: int = 0

    def now_ns(self) -> int:
        value = self.clock.now_ns()
        if type(value) is not int or value < 0:
            raise ContractError("clock returned invalid nanoseconds")
        return value

    def trace(self, name: str) -> None:
        if not self.guard_trace or self.guard_trace[-1] != name:
            self.guard_trace.append(name)


class _SkillGuardDriver:
    """Driver adapter enforcing controller budget/fresh-read guards for SkillExecutor."""

    def __init__(
        self,
        underlying: Any,
        state: _RunState,
        *,
        checkpoint: Callable[[str], Any] | None,
    ) -> None:
        self._underlying = underlying
        self._state = state
        self._checkpoint = checkpoint
        self._last_task: Task | None = None
        self._last_observation: Observation | None = None
        self._last_driver: Any = underlying
        self._intent_credit_at_resolve: dict[str, int] = {}
        self._resolved_effects: dict[str, _VerifiedEffect] = {}
        journal = _driver_getattr(underlying, "journal")
        if journal is not None:
            self.journal = journal

    def _require_open(self) -> None:
        pass

    def _pass_through(self, name: str) -> Any:
        return getattr(self._underlying, name)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._underlying, name)

    async def _checkpoint_name(self, name: str) -> None:
        if self._checkpoint is not None:
            deadline, reason = _state_deadline(self._state, reason="skill_checkpoint_timeout")
            try:
                await run_bounded(
                    defer_call(self._checkpoint, name),
                    clock=self._state.clock,
                    deadline_ns=deadline,
                    reason=reason,
                    controller=self._state.controller,
                    epoch=self._state.controller.epoch,
                )
            except DeadlineExceeded as exc:
                self._state.skill_wait_error = exc.reason
                raise
        self._state.controller.require_active()

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        self._state.guard.check_wall(self._state.controller)
        await self._checkpoint_name("skill_observe")
        effective_deadline, reason = _state_deadline(self._state, reason="observation_timeout")
        if deadline < effective_deadline:
            effective_deadline = deadline
            reason = "observation_timeout"
        try:
            observation = await run_bounded(
                defer_call(self._underlying.observe, scope, effective_deadline),
                clock=self._state.clock,
                deadline_ns=effective_deadline,
                reason=reason,
                controller=self._state.controller,
                epoch=self._state.controller.epoch,
            )
        except StopRequested:
            raise
        except DeadlineExceeded as exc:
            self._state.skill_wait_error = exc.reason
            raise
        await self._checkpoint_name("skill_observed")
        if isinstance(observation, Observation) and observation.scope_id != scope.id:
            raise _ConfigError("skill driver observation scope mismatch")
        return cast(Observation, observation)

    def _record_resolved_effect(self, action_id: str, step: Step, obs: Observation) -> None:
        if step.op not in ACT_OPS:
            return
        role: str | None = None
        label: str | None = None
        for node in obs.nodes:
            if node.ref == step.target:
                role = node.role
                label = node.label
                break
        self._resolved_effects[action_id] = _VerifiedEffect(
            op=step.op.value,
            target=step.target,
            role=role,
            label=label,
        )

    def resolve(self, step: Step, obs: Observation, task: Task) -> Any:
        self._state.controller.require_active(self._state.controller.epoch)
        self._last_task = task
        self._last_observation = obs
        raw = self._underlying.resolve(step, obs, task)
        if inspect.isawaitable(raw):

            async def _await_resolve() -> Any:
                resolved = await raw
                if isinstance(resolved, Intent):
                    self._intent_credit_at_resolve[resolved.action_id] = (
                        self._state.skill_wait_credit_ns
                    )
                    self._record_resolved_effect(resolved.action_id, step, obs)
                return resolved

            return _await_resolve()
        if isinstance(raw, Intent):
            self._intent_credit_at_resolve[raw.action_id] = self._state.skill_wait_credit_ns
            self._record_resolved_effect(raw.action_id, step, obs)
        return raw

    async def _fresh_read_or_refuse(self, intent: Intent) -> Result | None:
        task = self._last_task or self._state.task
        is_write = intent.effect in (Effect.DRAFT, Effect.COMMIT)
        observation = self._last_observation
        now = self._state.now_ns()
        if (
            observation is not None
            and now - observation.observed_ns > 5_000_000_000
            and not is_write
        ):
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.STALE,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        if not is_write:
            return None
        predispatch = getattr(self._state.ports, "predispatch_check", None)
        if predispatch is not None:
            pd_deadline, pd_reason = _state_deadline(
                self._state,
                cap_ns=int(getattr(self._state.ports, "approval_timeout_ns", 30_000_000_000)),
                reason="predispatch_check_timeout",
            )
            try:
                checked = await run_bounded(
                    defer_call(predispatch, intent, observation, task),
                    clock=self._state.clock,
                    deadline_ns=pd_deadline,
                    reason=pd_reason,
                    controller=self._state.controller,
                    epoch=intent.epoch,
                )
            except StopRequested:
                raise
            except DeadlineExceeded as exc:
                self._state.skill_wait_error = exc.reason
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.TIMEOUT,
                    effect=ResultEffect.NONE,
                    evidence_ref=None,
                )
            except Exception:
                checked = False
            self._state.controller.require_active(intent.epoch)
            if checked is not True:
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.REFUSAL,
                    effect=ResultEffect.NONE,
                    evidence_ref=None,
                )
        grant_provider = getattr(self._state.ports, "grant_provider", None)
        if grant_provider is not None:
            try:
                raw_grant = grant_provider(task, observation)
                if inspect.isawaitable(raw_grant):
                    g_deadline, g_reason = _state_deadline(
                        self._state, reason="grant_check_timeout"
                    )
                    grant = await run_bounded(
                        raw_grant,
                        clock=self._state.clock,
                        deadline_ns=g_deadline,
                        reason=g_reason,
                        controller=self._state.controller,
                        epoch=intent.epoch,
                    )
                else:
                    grant = raw_grant
            except StopRequested:
                raise
            except DeadlineExceeded as exc:
                self._state.skill_wait_error = exc.reason
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.REFUSAL,
                    effect=ResultEffect.NONE,
                    evidence_ref=None,
                )
            except Exception:
                grant = False
            if grant is False or (
                grant is not None
                and not isinstance(grant, bool)
                and (getattr(grant, "revoked", False) or getattr(grant, "denied", False))
            ):
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.REFUSAL,
                    effect=ResultEffect.NONE,
                    evidence_ref=None,
                )
        checks = task.checks
        if not checks:
            return None
        check = checks[0]
        if is_image_only_check(check):
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.BLOCKED,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        deadline = min(
            self._state.now_ns() + 250_000_000,
            self._state.guard.wall_deadline_ns,
        )
        try:
            verdict = await run_bounded(
                defer_call(self._underlying.read, check, deadline),
                clock=self._state.clock,
                deadline_ns=deadline,
                reason="fresh_read_timeout",
                controller=self._state.controller,
                epoch=intent.epoch,
            )
        except StopRequested:
            raise
        except DeadlineExceeded as exc:
            self._state.skill_wait_error = exc.reason
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.STALE,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        except Exception:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.STALE,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        from .verify import expected_check_id

        now = self._state.now_ns()
        if (
            not isinstance(verdict, Verdict)
            or verdict.check_id != expected_check_id(check)
            or verdict.observed_ns > now
            or now - verdict.observed_ns > 250_000_000
        ):
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.STALE,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        return None

    def _fail_pre_dispatch_journal(self, intent: Intent) -> None:
        if self._state.driver_owns_journal or self._state.journal is None:
            return
        try:
            receipt = self._state.journal.get_receipt(intent.action_id)
        except JournalError:
            return
        if receipt.state != ActionState.ISSUING:
            return
        evidence_ref = f"skillabort:{intent.action_id.replace('-', '')[:16]}"
        with contextlib.suppress(JournalError):
            self._state.journal.advance(
                receipt.id,
                ActionState.ISSUING,
                ActionState.FAILED,
                {
                    "read_back": True,
                    "evidence_ref": evidence_ref,
                    "reason": "interrupted",
                    "code": ErrorCode.INTERRUPTED.value,
                    "effect": "none",
                    "outcome": "failed",
                },
            )

    async def dispatch(self, intent: Intent, permit: Any) -> Result:
        self._state.guard.check_wall(self._state.controller)
        try:
            await self._checkpoint_name("skill_dispatch")
        except StopRequested:
            self._fail_pre_dispatch_journal(intent)
            raise
        except StepCancelled:
            self._fail_pre_dispatch_journal(intent)
            raise
        except DeadlineExceeded as exc:
            self._state.skill_wait_error = exc.reason
            self._fail_pre_dispatch_journal(intent)
            raise StopRequested("deadline_before_dispatch") from exc
        try:
            self._state.guard.ensure_primitives(1)
        except BudgetExceeded:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.BUDGET,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        try:
            refused = await self._fresh_read_or_refuse(intent)
        except StopRequested:
            self._fail_pre_dispatch_journal(intent)
            raise
        if refused is not None:
            return refused
        try:
            self._state.guard.consume_primitive(self._state.controller)
        except BudgetExceeded:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.BUDGET,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        now_dispatch = self._state.now_ns()
        dispatch_deadline, dispatch_reason = _state_deadline(self._state, reason="dispatch_timeout")
        active_cap = now_dispatch + MAX_STEP_TIMEOUT_MS * 1_000_000
        if active_cap < dispatch_deadline:
            dispatch_deadline = active_cap
            dispatch_reason = "dispatch_timeout"
        if intent.deadline_ns < dispatch_deadline:
            dispatch_deadline = intent.deadline_ns
            dispatch_reason = "dispatch_timeout"
        if now_dispatch > dispatch_deadline:
            self._state.skill_wait_error = dispatch_reason
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.TIMEOUT,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        underlying_called = False

        async def _run_underlying() -> Result:
            nonlocal underlying_called
            self._state.controller.require_active(intent.epoch)
            underlying_called = True
            raw_result = self._underlying.dispatch(intent, permit)
            return cast(Result, await _as_coro(raw_result))

        underlying_task: asyncio.Task[Any] = asyncio.create_task(_run_underlying())
        (
            value,
            error,
            interrupted,
            expired_reason,
        ) = await wait_issued_dispatch(
            underlying_task,
            controller=self._state.controller,
            clock=self._state.clock,
            deadline_ns=dispatch_deadline,
            deadline_reason=dispatch_reason,
            grace_s=1.0,
        )
        if expired_reason is not None:
            self._state.skill_wait_error = expired_reason
        if not underlying_called:
            self._fail_pre_dispatch_journal(intent)
            if error is not None and not isinstance(error, StopRequested):
                raise StopRequested("interrupted_before_dispatch") from error
            raise StopRequested("stop_latched")
        if interrupted or expired_reason is not None or self._state.controller.stopped:
            raise StopRequested("stop_latched")
        if error is not None:
            if isinstance(error, StopRequested):
                raise error
            raise error
        if isinstance(value, Result):
            self._state.dispatches += 1
            if intent.effect in (Effect.DRAFT, Effect.COMMIT):
                self._state.last_dispatch_started_ns = self._state.now_ns()
            try:
                await self._checkpoint_name("skill_dispatched")
            except DeadlineExceeded as exc:
                self._state.skill_wait_error = exc.reason
                raise StopRequested("deadline_after_dispatch") from exc
            return value
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.UNKNOWN,
            code=ErrorCode.UNCERTAIN,
            effect=ResultEffect.POSSIBLE,
            evidence_ref=None,
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        self._state.controller.require_active(self._state.controller.epoch)
        effective_deadline, reason = _state_deadline(self._state, reason="verification_timeout")
        if deadline < effective_deadline:
            effective_deadline = deadline
            reason = "verification_timeout"
        try:
            return cast(
                Verdict,
                await run_bounded(
                    defer_call(self._underlying.read, check, effective_deadline),
                    clock=self._state.clock,
                    deadline_ns=effective_deadline,
                    reason=reason,
                    controller=self._state.controller,
                    epoch=self._state.controller.epoch,
                ),
            )
        except StopRequested:
            raise
        except DeadlineExceeded as exc:
            self._state.skill_wait_error = exc.reason
            raise

    async def close(self) -> None:
        raw = self._underlying.close()
        if inspect.isawaitable(raw):
            await raw


def build_controller_config(
    task: Task,
    ports: RuntimePorts,
    stop: Any | None,
) -> tuple[
    Clock,
    StopController,
    PermitAuthority,
    Journal | None,
    bool,
    CompositeRegistry | None,
    tuple[Any, ...],
    Any,
]:
    if not isinstance(task, Task):
        raise _ConfigError("run requires a validated Task")
    scope = getattr(ports, "scope", None)
    if not isinstance(scope, Scope):
        raise _ConfigError("ports.scope must be a validated Scope")
    if task.scope_id != scope.id:
        raise _ConfigError("task and scope identifiers differ")
    primary = _primary_driver(ports)
    drivers = tuple(_ordered_drivers(ports))
    clock, controller, authority, _ = _resolve_clock_controller_authority(ports, primary, stop)
    journal, driver_owns_journal = _resolve_journal(ports, drivers)
    registry = _resolve_registry(ports, drivers)
    return clock, controller, authority, journal, driver_owns_journal, registry, drivers, primary


async def build_executor(task: Task, ports: RuntimePorts, stop: Any | None = None) -> Executor:
    clock, controller, authority, journal, driver_owns, registry, _drivers, primary = (
        build_controller_config(task, ports, stop)
    )
    scope = ports.scope
    run_id = getattr(ports, "run_id", None) or getattr(primary, "run_id", None) or new_uuid4()
    tracker = getattr(ports, "budget", None)
    if tracker is None:
        tracker = (
            journal.budget
            if journal is not None
            else BudgetTracker(ports.budget_caps, mono_ns=clock.now_ns)
        )
    guard = _make_budget_guard(ports, clock, tracker, str(run_id), task)
    timings = TimingRecorder(clock.now_ns, journal=None, run_id=str(run_id))
    event_bus = getattr(ports, "event_bus", None)
    if event_bus is None:
        event_bus = BoundedEventBus(clock=clock)
    return Executor(
        task,
        scope,
        primary,
        registry=registry,
        controller=controller,
        authority=authority,
        clock=clock,
        journal=journal,
        driver_owns_journal=driver_owns,
        budget=tracker,
        budget_guard=guard,
        run_id=str(run_id),
        surface_provider=getattr(ports, "surface_provider", None),
        frame_provider=getattr(ports, "frame_provider", None),
        approval_provider=getattr(ports, "approval_provider", None),
        confirmation_provider=getattr(ports, "confirmation_provider", None),
        grant_provider=getattr(ports, "grant_provider", None),
        predispatch_check=getattr(ports, "predispatch_check", None),
        driver_for_step=_driver_for_step_factory(
            ports, scope, _drivers, primary, guard, clock, controller
        ),
        driver_for_check=_driver_for_check_factory(ports, _drivers, primary),
        navigation_predicate=getattr(ports, "navigation_predicate", None),
        reconciler=getattr(ports, "reconciler", None),
        event_bus=event_bus,
        sleep=getattr(ports, "sleep", None),
        timings=timings,
        checkpoint=getattr(ports, "checkpoint", None),
        verify_wait_ns=int(getattr(ports, "verify_wait_ns", None) or VERIFY_WAIT_NS),
        navigation_wait_ns=int(getattr(ports, "navigation_wait_ns", None) or NAVIGATION_WAIT_NS),
        approval_timeout_ns=int(getattr(ports, "approval_timeout_ns", 30_000_000_000)),
    )


def _driver_for_step_factory(
    ports: RuntimePorts,
    scope: Scope,
    drivers: Sequence[Any],
    primary: Any,
    guard: BudgetGuard,
    clock: Clock,
    controller: StopController,
) -> Callable[[Step, Observation, Task], Any]:
    lane_drivers = getattr(ports, "lane_drivers", None) or {}
    normalized: dict[Lane, Any] = {}
    if isinstance(lane_drivers, Mapping):
        for key, value in lane_drivers.items():
            if isinstance(key, Lane):
                normalized[key] = value
            elif isinstance(key, str):
                with contextlib.suppress(ValueError):
                    normalized[Lane(key)] = value

    def _registry_has(driver: Any, operation_id: str) -> bool:
        reg = _driver_registry(driver)
        if reg is None:
            return False
        try:
            return reg.get_operation(operation_id) is not None
        except Exception:
            return False

    async def _select(
        step: Step, observation: Observation, task: Task
    ) -> tuple[Any, Observation] | Any:
        del task
        if step.op != StepOp.INVOKE:
            return primary
        if _registry_has(primary, step.target):
            return primary
        for lane in (Lane.TOOL, Lane.BROWSER, Lane.DESKTOP):
            candidate = normalized.get(lane)
            if candidate is None or candidate is primary:
                continue
            if not _registry_has(candidate, step.target):
                continue
            # Lane change requires a fresh scope validation and observation.
            controller.require_active()
            guard.check_wall(controller)
            deadline = min(
                guard.wall_deadline_ns,
                clock.now_ns() + max(1, guard.remaining_active_ns()),
            )
            raw = candidate.observe(scope, deadline)
            fresh = await raw if inspect.isawaitable(raw) else raw
            if not isinstance(fresh, Observation):
                raise StepRefused("lane_observation_invalid", code=ErrorCode.UNAVAILABLE)
            if fresh.scope_id != scope.id:
                raise StepRefused("lane_scope_mismatch", code=ErrorCode.MISMATCH)
            controller.require_active()
            return (candidate, fresh)
        return primary

    return _select


def _driver_for_check_factory(
    ports: RuntimePorts,
    drivers: Sequence[Any],
    primary: Any,
) -> Callable[[Check], Any]:
    readers = getattr(ports, "readers", None)

    def _select(check: Check) -> Any:
        if (
            isinstance(readers, Mapping)
            and check.reader in readers
            and readers[check.reader] is not None
        ):
            return readers[check.reader]
        for driver in drivers:
            reg = _driver_registry(driver)
            if reg is None:
                continue
            try:
                if reg.get_reader(check.reader) is not None:
                    return driver
            except Exception:
                continue
        return primary

    return _select


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _wait_with_stop(
    awaitable: Awaitable[Any],
    controller: StopController,
    *,
    epoch: int | None = None,
    external_stop: Any | None = None,
) -> Any:
    """Run provider/observation work in its own task beside a stop-wait task."""

    async def runner() -> Any:
        return await awaitable

    work: asyncio.Task[Any] = asyncio.create_task(runner())

    async def wait_stop() -> None:
        await controller.wait_stopped()

    stop_task = asyncio.create_task(wait_stop())
    try:
        done, _pending = await asyncio.wait({work, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if stop_task in done and work not in done:
            work.cancel()
            with contextlib.suppress(BaseException):
                await work
            raise StepCancelled("stop_latched")
        stop_task.cancel()
        with contextlib.suppress(BaseException):
            await stop_task
        try:
            result = work.result()
        except asyncio.CancelledError as exc:
            raise StepCancelled("cancelled") from exc
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc
        controller.require_active(epoch if epoch is not None else controller.epoch)
        if external_stop is not None:
            checker = getattr(external_stop, "check", None)
            if callable(checker):
                try:
                    checker(controller.epoch)
                except StopRequested as exc:
                    raise StepCancelled("stop_latched") from exc
        return result
    except asyncio.CancelledError:
        work.cancel()
        stop_task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(work, stop_task, return_exceptions=True)
        raise
    finally:
        if not stop_task.done():
            stop_task.cancel()
            with contextlib.suppress(BaseException):
                await stop_task


def _terminal_journal_fields(status: TerminalStatus) -> tuple[str, str]:
    if status == TerminalStatus.VERIFIED:
        return ("COMPLETED", ErrorCode.OK.value)
    if status == TerminalStatus.CANCELLED:
        return ("ABORTED", ErrorCode.INTERRUPTED.value)
    if status == TerminalStatus.NEEDS_REVIEW:
        return ("FAILED", ErrorCode.UNCERTAIN.value)
    if status == TerminalStatus.BLOCKED:
        return ("FAILED", ErrorCode.BLOCKED.value)
    return ("FAILED", ErrorCode.REFUSAL.value)


# Action deadlines are rounded down to whole milliseconds, a little before the wall limit.
_WALL_ROUNDING_NS = 20_000_000


def _ended_by_wall_limit(state: _RunState, reason: str) -> bool:
    """An action can see the wall limit just before the watchdog does.

    It then ends by itself, or trips the same automatic stop. Both are the time
    limit, not somebody's stop: that one carries its own reason.
    """
    if reason not in ("stop_latched", "deadline_elapsed"):
        return False
    ended_ns = state.now_ns()
    if state.controller.stopped:
        if state.controller.reason is not StopReason.OTHER:
            return False
        ended_ns = state.controller.fence_ns or 0
    return ended_ns >= state.guard.wall_deadline_ns - _WALL_ROUNDING_NS


def _report_from_state(
    state: _RunState,
    *,
    status: TerminalStatus,
    reason: str,
    evidence_refs: Sequence[str | None] = (),
    verdicts: Sequence[Verdict] = (),
    receipts: Sequence[Receipt] | None = None,
    noop: bool = False,
    clarification: str | None = None,
    skill: str | None = None,
    issues: Sequence[Issue] = (),
    remaining_goal: RemainingGoal | None = None,
) -> RunReport:
    if state.wall_expired or (not state.budget_expired and _ended_by_wall_limit(state, reason)):
        state.wall_expired = True
        status = TerminalStatus.CANCELLED
        reason = "wall_limit_exceeded"
    elif state.budget_expired and status != TerminalStatus.VERIFIED:
        status = TerminalStatus.BLOCKED
        reason = "budget_exhausted"
    all_receipts = tuple(receipts if receipts is not None else state.receipts)
    snapshot = state.guard.tracker.snapshot(state.run_id)
    timings = state.timings.timings()
    timings_ns: dict[str, int] = {}
    for timing in timings:
        key = timing.stage.value if hasattr(timing.stage, "value") else str(timing.stage)
        timings_ns[key] = timings_ns.get(key, 0) + timing.duration_ns
    outstanding = tuple(
        receipt.action_id
        for receipt in all_receipts
        if receipt.state in ("ISSUING", "ACK", "UNCERTAIN", "BLOCKED")
    )
    merged_verdicts: list[Verdict] = []
    for verdict in (*state.verdicts, *verdicts):
        vkey = (verdict.state.value, verdict.check_id, verdict.evidence_ref, verdict.observed_ns)
        if not any(
            (existing.state.value, existing.check_id, existing.evidence_ref, existing.observed_ns)
            == vkey
            for existing in merged_verdicts
        ):
            merged_verdicts.append(verdict)
    all_verdicts = tuple(merged_verdicts)
    refs = _dedupe_evidence(
        [
            *evidence_refs,
            *(verdict.evidence_ref for verdict in all_verdicts),
            *(receipt.evidence_ref for receipt in all_receipts),
            *(receipt.check_ref for receipt in all_receipts),
        ]
    )
    run_state, terminal_code = _terminal_journal_fields(status)
    state.terminal_status = status
    state.terminal_code = terminal_code
    state.terminal_run_state = run_state
    report = RunReport(
        run_id=state.run_id,
        task_id=str(state.task.id),
        status=status,
        reason=_safe_reason(reason),
        evidence_refs=refs,
        receipts=all_receipts,
        verdicts=all_verdicts,
        cost_micro_usd=snapshot.spent_micro_usd,
        confirmed_cost_micro_usd=snapshot.confirmed_micro_usd,
        estimated_cost_micro_usd=snapshot.estimated_micro_usd,
        provider_requests=snapshot.requests_used,
        primitives=snapshot.primitives_used,
        active_ns=max(state.guard.active_elapsed_ns, snapshot.active_ns_used),
        wall_ns=state.guard.wall_elapsed_ns(),
        timings=timings,
        timings_ns=timings_ns,
        planner_calls=state.planner_calls,
        dispatches=state.dispatches,
        noop=noop,
        outstanding_actions=outstanding,
        clarification=clarification,
        skill=skill,
        issues=tuple(issues),
        guard_trace=tuple(state.guard_trace),
        remaining_goal=remaining_goal,
    )
    if status == TerminalStatus.VERIFIED:
        _emit_capture_event(state, report)
    return report


def _safe_clarification(message: str | None) -> str | None:
    if message is None:
        return None
    masked = mask_text(str(message))
    cleaned = " ".join(masked.split())
    return cleaned[:512] if cleaned else None


def _state_deadline(
    state: _RunState,
    *,
    cap_ns: int | None = None,
    reason: str = "deadline_elapsed",
) -> tuple[int, str]:
    now = state.now_ns()
    wall = state.guard.wall_deadline_ns
    active = now + max(1, state.guard.remaining_active_ns())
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


def _deadline_terminal(exc: DeadlineExceeded) -> tuple[TerminalStatus, str]:
    if exc.reason == "wall_limit_exceeded":
        return TerminalStatus.CANCELLED, "wall_limit_exceeded"
    if exc.reason == "budget_exhausted":
        return TerminalStatus.BLOCKED, "budget_exhausted"
    return TerminalStatus.BLOCKED, _safe_reason(exc.reason, "deadline_elapsed")


async def _run_deadline_watchdog(state: _RunState) -> None:
    """Global wall/active timer; trips the stop fence even for blocked awaits."""
    while not state.controller.stopped:
        now = state.now_ns()
        if now > state.guard.wall_deadline_ns:
            state.wall_expired = True
            with contextlib.suppress(Exception):
                state.controller.trip(StopReason.OTHER)
            return
        if not state.guard.paused and state.guard.remaining_active_ns() <= 0:
            state.budget_expired = True
            with contextlib.suppress(Exception):
                state.controller.trip(StopReason.OTHER)
            return
        remaining_ns = max(1, state.guard.wall_deadline_ns - now)
        active_remaining = state.guard.remaining_active_ns()
        if not state.guard.paused and active_remaining > 0:
            remaining_ns = min(remaining_ns, active_remaining)
        wait_s = min(max(remaining_ns / 1_000_000_000.0, 0.0005), 0.01)
        await asyncio.sleep(wait_s)


async def _observe_primary(state: _RunState, *, reason: str = "observe") -> Observation:
    state.guard.check_wall(state.controller)
    await state.executor._checkpoint("observe")
    state.trace("observe")
    started = state.now_ns()
    deadline, deadline_reason = _state_deadline(state, reason="observation_timeout")
    try:
        observation = await run_bounded(
            defer_call(state.primary.observe, state.scope, deadline),
            clock=state.clock,
            deadline_ns=deadline,
            reason=deadline_reason,
            controller=state.controller,
            epoch=state.controller.epoch,
        )
    except StopRequested as exc:
        raise StepCancelled("stop_latched") from exc
    state.timings.record(
        Stage.CAPTURE,
        started_ns=started,
        ended_ns=state.now_ns(),
        run_id=state.run_id,
        emit=True,
    )
    if not isinstance(observation, Observation):
        raise _ConfigError("driver returned an invalid Observation")
    if observation.scope_id != state.scope.id or observation.scope_id != state.task.scope_id:
        raise _ConfigError("observation scope does not match task scope")
    if observation.run_id != state.run_id and not state.receipts and state.planner_calls == 0:
        # Adopt the driver-owned run identity before any receipt/usage exists.
        state.run_id = observation.run_id
        state.executor.run_id = observation.run_id
        state.guard.run_id = observation.run_id
        state.timings.set_run(observation.run_id)
    if state.capture_entry_signature is None and _capture_session(state) is not None:
        try:
            from ..learning.capture import capture_entry_signature

            state.capture_entry_signature = capture_entry_signature(observation)
        except Exception:
            pass
    return observation


async def _resolved(value: Any) -> Any:
    return value


def _final_verify(
    state: _RunState,
    *,
    not_before_ns: int,
    attempt_once: bool = False,
) -> Awaitable[VerificationResult]:
    checks = tuple(state.task.checks)
    if not checks:
        return _immediate_verification("no_verification_checks")
    driver_selector = _driver_for_check_factory(state.ports, state.drivers, state.primary)
    deadline, deadline_reason = _state_deadline(state, reason="verification_timeout")
    return verify_checks(
        checks,
        driver_for_check=lambda check: cast(Driver, driver_selector(check)),
        task=state.task,
        registry=state.registry,
        clock=state.clock,
        controller=state.controller,
        not_before_ns=not_before_ns,
        deadline_ns=deadline,
        deadline_reason=deadline_reason,
        wait_ns=int(getattr(state.ports, "verify_wait_ns", None) or VERIFY_WAIT_NS),
        navigation=False,
        navigation_predicate=getattr(state.ports, "navigation_predicate", None),
        attempt_once=attempt_once,
        sleep=getattr(state.ports, "sleep", None),
        event_bus=getattr(state.ports, "event_bus", None) or state.executor.event_bus,
        event_run_id=state.executor.run_id,
        on_poll=lambda attempt: _verify_checkpoint(state, attempt),
    )


async def _immediate_verification(reason: str) -> VerificationResult:
    return VerificationResult(ok=False, state="unknown", reason=reason, errors=(reason,))


async def _verify_checkpoint(state: _RunState, attempt: int) -> None:
    del attempt
    await state.executor._checkpoint("verify_poll")
    state.controller.require_active()
    state.guard.check_wall(state.controller)


def _validate_trusted_checks(state: _RunState) -> str | None:
    for check in state.task.checks:
        reason = validate_check(check, state.task, state.registry)
        if reason is not None:
            return reason
    return None


def _make_planner_context(
    state: _RunState,
    observation: Observation,
    *,
    repair_trigger: str | None,
) -> PlannerContext:
    frame: Frame | None = None
    if observation.frame_id is not None:
        frame_provider = getattr(state.ports, "frame_provider", None)
        if callable(frame_provider):
            try:
                frame = frame_provider(observation)
            except Exception:
                frame = None
        if frame is None:
            frame = state.executor._frame_for(observation, state.primary)
    provider = getattr(state.ports, "safe_observation_provider", None)
    if callable(provider):
        safe = provider(observation, state.scope)
        if not isinstance(safe, SafeObservation):
            raise PlannerContextError("safe observation provider returned invalid value")
    else:
        safe = redact(observation, state.scope, frame=frame)
    allowed_ops = _ordered_allowed_operations(state.ports, state.task, state.drivers)
    offered: list[Any] = []
    knowledge = getattr(state.ports, "knowledge", None)
    runtime = getattr(state.ports, "skill_runtime", None)
    if isinstance(knowledge, KnowledgeRegistry) and isinstance(runtime, SkillRuntimeContext):
        try:
            context = _match_context_for_runtime(runtime)
            matcher = KnowledgeMatcher(knowledge, scope=state.scope, context=context)
            offered = [
                candidate
                for candidate in matcher.offer(state.task, observation, context=context, limit=3)
                if candidate.digest not in state.disabled_skill_digests
            ]
            if state.verified_effects:
                # A skill always starts at its first step, so offering one now
                # could repeat an effect this run has already verified.
                offered = []
        except Exception:
            offered = []
    state.offered_skills = offered
    skill_ids = tuple(candidate.name for candidate in offered)
    skill_ids = tuple(dict.fromkeys(skill_ids))
    return PlannerContext(
        task=state.task,
        observation=observation,
        safe_observation=safe,
        frame=frame,
        registry=state.registry,
        allowed_operations=allowed_ops,
        skill_ids=skill_ids,
        verdicts=tuple(state.verdicts),
        receipts=_receipt_summaries(state.receipts),
        previous_failure=state.previous_failure,
        focus_ref=_focus_ref(observation),
        provenance="controller",
        cross_app_initial=False,
        repair_trigger=repair_trigger,
        verified_checkpoint=bool(state.verdicts and state.previous_failure is None),
        epoch=state.controller.epoch,
        remaining_goal=state.remaining_goal,
    )


def _focus_ref(observation: Observation) -> str | None:
    for node in observation.nodes:
        if (
            getattr(node, "visible", False)
            and getattr(node, "enabled", False)
            and node.role in ("textbox", "button", "entry", "link", "menuitem")
        ):
            return node.ref
    if observation.nodes:
        return observation.nodes[0].ref
    return None


def _match_context_for_runtime(runtime: SkillRuntimeContext) -> MatchContext:
    now_source: Any = runtime.now_utc
    if callable(now_source):
        now_value: Any = now_source()
    else:
        now_value = now_source
    if now_value is None:
        import datetime

        now_value = datetime.datetime.now(datetime.UTC)
    return MatchContext(
        scope=runtime.scope,
        profile_version=runtime.profile_version,
        locale=runtime.locale,
        origin=runtime.origin,
        bundle_id=runtime.bundle_id,
        app_build=runtime.app_build,
        account_scope=runtime.account_scope,
        screen=runtime.screen,
        trusted_facts=dict(runtime.trusted_facts),
        now_utc=now_value,
        grant=runtime.grant,
    )


async def _call_planner(
    state: _RunState,
    planner: Any,
    context: PlannerContext,
    *,
    deadline_ns: int,
) -> Proposal:
    state.guard.check_wall(state.controller)
    await state.executor._checkpoint("planner")
    state.trace("planner")
    uses_journal_budget = getattr(state.ports, "planner_uses_journal_budget", None)
    if uses_journal_budget is None:
        uses_journal_budget = isinstance(getattr(planner, "_journal", None), Journal)
    if not uses_journal_budget:
        try:
            state.guard.ensure_provider_request()
        except BudgetExceeded as exc:
            raise StepRefused("budget_exhausted", code=ErrorCode.BUDGET) from exc
    started = state.now_ns()
    decide_detailed = getattr(planner, "decide_detailed", None)
    planner_method = decide_detailed if callable(decide_detailed) else planner.decide
    state.planner_calls += 1
    bounded_deadline, bounded_reason = _state_deadline(state, reason="planner_timeout")
    bounded_deadline = min(bounded_deadline, deadline_ns)
    try:
        try:
            raw = await run_bounded(
                defer_call(planner_method, context, deadline_ns),
                clock=state.clock,
                deadline_ns=bounded_deadline,
                reason=bounded_reason,
                controller=state.controller,
                epoch=state.controller.epoch,
            )
        except StopRequested as exc:
            raise StepCancelled("stop_latched") from exc
    finally:
        if not uses_journal_budget:
            with contextlib.suppress(Exception):
                state.guard.record_external_request()
        ended = state.now_ns()
        state.timings.record(
            Stage.PROVIDER_START,
            started_ns=started,
            ended_ns=ended,
            run_id=state.run_id,
            emit=True,
        )
    outcome_holder = raw
    timing_obj = getattr(outcome_holder, "timing", None)
    proposal = getattr(outcome_holder, "proposal", outcome_holder)
    state.timings.record(
        Stage.PROVIDER_COMPLETE_PROPOSAL,
        started_ns=started,
        ended_ns=state.now_ns(),
        run_id=state.run_id,
        emit=True,
    )
    if timing_obj is not None:
        with contextlib.suppress(Exception):
            if timing_obj.first_byte_ns is not None:
                state.timings.record(
                    Stage.PROVIDER_FIRST_BYTE,
                    started_ns=timing_obj.start_ns,
                    ended_ns=max(timing_obj.start_ns, timing_obj.first_byte_ns),
                    run_id=state.run_id,
                    emit=True,
                )
    state.timings.record(
        Stage.PROVIDER_PLAN_READY,
        started_ns=started,
        ended_ns=state.now_ns(),
        run_id=state.run_id,
        emit=True,
    )
    state.controller.require_active(state.controller.epoch)
    if not isinstance(proposal, Proposal):
        raise StepRefused("invalid_planner_proposal", code=ErrorCode.INVALID)
    return proposal


def _planner_factory(
    state: _RunState,
) -> Any | None:
    planner = getattr(state.ports, "planner", None)
    if planner is not None:
        return planner
    factory = getattr(state.ports, "planner_factory", None)
    if callable(factory):
        return factory(
            run_id=state.run_id,
            journal=state.journal,
            controller=state.controller,
            stop=state.controller,
            clock=state.clock,
        )
    return None


def _record_failure(
    state: _RunState,
    *,
    surface: str,
    operation: str,
    target: str,
    check: str,
    code: ErrorCode = ErrorCode.MISMATCH,
    reason: str = "verification_failed",
) -> bool:
    key = (surface, operation, target, check)
    state.repeat_failures[key] = state.repeat_failures.get(key, 0) + 1
    state.previous_failure = PreviousFailure(
        code=code.value,
        reason=_safe_reason(reason),
        target_ref=target if is_resource_ref(target) else None,
        attempt=state.repeat_failures[key],
    )
    return state.repeat_failures[key] >= 2


async def _verify_after_skill_or_direct(
    state: _RunState,
    *,
    not_before_ns: int,
    skill_name: str | None = None,
) -> tuple[TerminalStatus, str, tuple[str, ...], tuple[Verdict, ...]]:
    verification = await _final_verify(state, not_before_ns=not_before_ns)
    if verification.ok:
        state.verdicts.extend(verification.verdicts)
        return (
            TerminalStatus.VERIFIED,
            "task_verified",
            verification.evidence_refs,
            verification.verdicts,
        )
    # Determine whether the last action was consequential; any write needs review.
    last_write = any(
        receipt.effect in (Effect.DRAFT.value, Effect.COMMIT.value)
        or receipt.state in ("UNCERTAIN", "BLOCKED")
        for receipt in state.receipts
    )
    if last_write:
        return (
            TerminalStatus.NEEDS_REVIEW,
            "final_verification_failed",
            verification.evidence_refs,
            verification.verdicts,
        )
    return (
        TerminalStatus.BLOCKED,
        "final_verification_failed",
        verification.evidence_refs,
        verification.verdicts,
    )


def _capture_session(state: _RunState) -> Any | None:
    session = getattr(state.ports, "capture", None)
    if session is None:
        return None
    try:
        if getattr(session, "active", False) is not True:
            return None
    except Exception:
        return None
    return session


def _capture_mark_ineligible(state: _RunState, reason: str) -> None:
    if _capture_session(state) is None:
        return
    if state.capture_ineligible_reason is None:
        state.capture_ineligible_reason = reason


def _capture_maps(state: _RunState) -> list[Any]:
    knowledge = getattr(state.ports, "knowledge", None)
    if not isinstance(knowledge, KnowledgeRegistry):
        return []
    try:
        return [bundle.map for bundle in knowledge.active_bundles(state.scope)]
    except Exception:
        return []


def _capture_profile_rev(state: _RunState) -> str | None:
    runtime = getattr(state.ports, "skill_runtime", None)
    if isinstance(runtime, SkillRuntimeContext):
        return str(runtime.profile_version)
    for map_doc in _capture_maps(state):
        version = str(map_doc.fingerprint.profile_version)
        if version.startswith(state.task.profile + "@"):
            return version
    return None


_KNOWN_CAPTURE_EFFECTS = frozenset({"read", "draft", "commit"})
_CAPTURE_DESTINATION_ARGS = frozenset(
    {
        "dest",
        "destination",
        "path",
        "file",
        "filename",
        "resource",
        "root",
        "source",
        "recipient",
        "to",
        "cc",
        "bcc",
        "email",
        "account",
        "domain",
        "url",
        "uri",
        "tool",
        "operation",
        "rule",
    }
)


def _capture_record_step(
    state: _RunState,
    step: Step,
    observation: Observation,
    effect: str,
) -> None:
    if _capture_session(state) is None or state.capture_ineligible_reason is not None:
        return
    maps = _capture_maps(state)
    if not maps:
        _capture_mark_ineligible(state, "missing_reviewed_map")
        return
    if not isinstance(effect, str) or effect not in _KNOWN_CAPTURE_EFFECTS:
        _capture_mark_ineligible(state, "unknown_effect")
        return
    try:
        from ..learning.capture import build_capture_step

        meta = build_capture_step(
            step,
            observation,
            state.task,
            maps,
            effect=effect,
        )
    except Exception:
        _capture_mark_ineligible(state, "unrecordable_step")
        return
    if meta.semantic_anchor_id.startswith("unmapped-"):
        _capture_mark_ineligible(state, "unregistered_anchor")
        return
    if meta.tainted_controls:
        _capture_mark_ineligible(state, "tainted_control")
        return
    if meta.effect not in _KNOWN_CAPTURE_EFFECTS:
        _capture_mark_ineligible(state, "unknown_effect")
        return
    state.capture_steps.append(
        {
            "op": meta.op,
            "semantic_anchor_id": meta.semantic_anchor_id,
            "slot_names": list(meta.slot_names),
            "slot_types": list(meta.slot_types),
            "transition_keys": list(meta.transition_keys),
            "effect": meta.effect,
            "tainted_controls": list(meta.tainted_controls),
        }
    )


def _capture_record_batch(
    state: _RunState,
    steps: Sequence[Step],
    observation: Observation,
    outcomes: Sequence[Any],
) -> None:
    if _capture_session(state) is None:
        return
    if state.capture_ineligible_reason is not None:
        return
    state.capture_expected_steps += len(steps)
    if len(steps) != len(outcomes):
        _capture_mark_ineligible(state, "incomplete_step_set")
        return
    for step, outcome in zip(steps, outcomes, strict=True):
        receipt = getattr(outcome, "receipt", None)
        if receipt is None or getattr(receipt, "state", None) != "VERIFIED":
            _capture_mark_ineligible(state, "unverified_step")
            return
        effect = getattr(receipt, "effect", None)
        if not isinstance(effect, str) or effect not in _KNOWN_CAPTURE_EFFECTS:
            _capture_mark_ineligible(state, "unknown_effect")
            return
        _capture_record_step(state, step, observation, effect)


def _capture_slot_type(kind: SlotKind) -> str | None:
    return {
        SlotKind.TEXT: "text",
        SlotKind.INT: "int",
        SlotKind.BOOL: "bool",
        SlotKind.RESOURCE: "resource",
    }.get(kind)


def _capture_record_skill_result(state: _RunState, result: Any) -> None:
    if _capture_session(state) is None or state.capture_ineligible_reason is not None:
        return
    status_value = str(
        getattr(getattr(result, "status", None), "value", getattr(result, "status", ""))
    )
    if status_value != "verified":
        _capture_mark_ineligible(state, "skill_not_verified")
        return
    digest = getattr(result, "digest", None)
    if not isinstance(digest, str):
        _capture_mark_ineligible(state, "missing_bundle_digest")
        return
    knowledge = getattr(state.ports, "knowledge", None)
    if not isinstance(knowledge, KnowledgeRegistry):
        _capture_mark_ineligible(state, "missing_knowledge_registry")
        return
    try:
        bundle = knowledge.load(digest, state.scope)
    except Exception:
        _capture_mark_ineligible(state, "bundle_load_failed")
        return
    receipts = list(getattr(result, "receipts", ()))
    steps = list(bundle.skill.steps)
    state.capture_expected_steps += len(steps)
    if len(receipts) != len(steps):
        _capture_mark_ineligible(state, "incomplete_skill_receipts")
        return
    if [int(getattr(item, "step_index", -1)) for item in receipts] != list(range(len(steps))):
        _capture_mark_ineligible(state, "skill_receipt_order_mismatch")
        return
    if any(str(getattr(item, "state", "")) != "VERIFIED" for item in receipts):
        _capture_mark_ineligible(state, "unverified_skill_step")
        return
    anchors = {item.id: item for screen in bundle.map.screens for item in screen.anchors}
    screen_by_anchor: dict[str, str] = {}
    for map_screen in bundle.map.screens:
        for map_anchor in map_screen.anchors:
            screen_by_anchor.setdefault(map_anchor.id, map_screen.id)
    for index, step in enumerate(steps):
        step_anchor = anchors.get(step.anchor)
        if step_anchor is None:
            _capture_mark_ineligible(state, "missing_skill_anchor")
            return
        bound_args: list[tuple[str, str]] = []
        if step_anchor.operation is not None:
            for param in step_anchor.params or []:
                slot_name = step.bind.get(param)
                if slot_name is None:
                    _capture_mark_ineligible(state, "missing_skill_binding")
                    return
                bound_args.append((param, slot_name))
        elif step.op in ("fill", "press", "scroll"):
            arg_name = {"fill": "value", "press": "key", "scroll": "delta"}[step.op]
            slot_name = step.bind.get(arg_name)
            if slot_name is None:
                _capture_mark_ineligible(state, "missing_skill_binding")
                return
            bound_args.append((arg_name, slot_name))
        elif step.bind:
            _capture_mark_ineligible(state, "unexpected_skill_binding")
            return
        slot_names: list[str] = []
        slot_types: list[str] = []
        for arg_name, slot_name in bound_args:
            slot = state.task.slots.get(slot_name)
            if slot is None:
                _capture_mark_ineligible(state, "missing_task_slot")
                return
            slot_type = _capture_slot_type(slot.kind)
            if slot_type is None or slot.kind == SlotKind.SECRET_REF:
                _capture_mark_ineligible(state, "unsupported_task_slot")
                return
            slot_type = str(slot_type)
            declared = bundle.skill.inputs.get(slot_name)
            if declared != slot_type:
                _capture_mark_ineligible(state, "task_slot_type_mismatch")
                return
            if slot.origin == SlotOrigin.UNTRUSTED and (
                arg_name.lower() in _CAPTURE_DESTINATION_ARGS or step_anchor.operation is not None
            ):
                _capture_mark_ineligible(state, "tainted_control")
                return
            slot_names.append(slot_name)
            slot_types.append(str(slot_type))
        transitions: list[str] = []
        screen_id = screen_by_anchor.get(step.anchor, bundle.skill.entry)
        owning_screen = next((item for item in bundle.map.screens if item.id == screen_id), None)
        if owning_screen is not None:
            for transition in owning_screen.allowed_transitions:
                if transition.via == step.anchor:
                    transitions.append(
                        f"{owning_screen.id}->{transition.to}:{transition.via}:"
                        f"{transition.destination or ''}"
                    )
        effect = str(getattr(receipts[index], "effect", ""))
        if effect not in _KNOWN_CAPTURE_EFFECTS:
            _capture_mark_ineligible(state, "unknown_effect")
            return
        state.capture_steps.append(
            {
                "op": step.op,
                "semantic_anchor_id": step.anchor,
                "slot_names": slot_names,
                "slot_types": slot_types,
                "transition_keys": list(dict.fromkeys(transitions)),
                "effect": effect,
                "tainted_controls": [],
            }
        )


def _emit_capture_event(state: _RunState, report: RunReport) -> None:
    if state.capture_emitted or report.noop:
        return
    session = _capture_session(state)
    if session is None:
        return
    state.capture_emitted = True
    if state.capture_ineligible_reason is not None:
        return
    if not state.capture_steps:
        return
    if len(state.capture_steps) != state.capture_expected_steps:
        state.capture_ineligible_reason = "incomplete_capture_steps"
        return
    if state.capture_entry_signature is None:
        state.capture_ineligible_reason = "missing_entry_signature"
        return
    profile_rev = _capture_profile_rev(state)
    if profile_rev is None:
        state.capture_ineligible_reason = "missing_profile_revision"
        return
    if state.capture_human_correction:
        state.capture_ineligible_reason = "human_correction"
        return
    try:
        from ..knowledge.registry import scope_hash as knowledge_scope_hash
        from ..learning.capture import VerifiedRunEvent
        from .verify import expected_check_id

        check_ids: list[str] = []
        for check in state.task.checks:
            check_id = expected_check_id(check)
            if check_id not in check_ids:
                check_ids.append(check_id)
        ordered_ops = tuple(str(item["op"]) for item in state.capture_steps)
        anchors = tuple(str(item["semantic_anchor_id"]) for item in state.capture_steps)
        slot_names: list[str] = []
        slot_types: list[str] = []
        transition_keys: list[str] = []
        effects: list[str] = []
        tainted: list[str] = []
        for item in state.capture_steps:
            effect = str(item["effect"])
            if effect not in _KNOWN_CAPTURE_EFFECTS:
                state.capture_ineligible_reason = "unknown_effect"
                return
            slot_names.extend(str(name) for name in item["slot_names"])
            slot_types.extend(str(kind) for kind in item["slot_types"])
            for key in item["transition_keys"]:
                if key not in transition_keys:
                    transition_keys.append(str(key))
            effects.append(effect)
            for name in item["tainted_controls"]:
                if name not in tainted:
                    tainted.append(str(name))
        if tainted:
            state.capture_ineligible_reason = "tainted_control"
            return
        failed_checks = tuple(
            verdict.check_id
            for verdict in report.verdicts
            if getattr(getattr(verdict, "state", None), "value", verdict.state) != "pass"
        )
        if failed_checks:
            state.capture_ineligible_reason = "failed_check"
            return
        event = VerifiedRunEvent(
            scope_hash=knowledge_scope_hash(state.scope),
            family=state.task.profile,
            profile_rev=profile_rev,
            entry_signature=state.capture_entry_signature,
            ordered_op_ids=ordered_ops,
            semantic_anchor_ids=anchors,
            slot_names=tuple(slot_names),
            slot_types=tuple(slot_types),
            check_ids=tuple(check_ids),
            transition_keys=tuple(transition_keys),
            source_task_id=state.task.id,
            effects=tuple(effects),
            failed_checks=(),
            human_correction=False,
            tainted_controls=(),
            evaluation_tags=tuple(str(tag) for tag in getattr(state.ports, "capture_tags", ())),
            dataset_split="dev",
            cost_micro_usd=report.cost_micro_usd,
            duration_ns=report.wall_ns,
        )
        session.observe_verified(event)
    except Exception:
        return


def _sync_receipts_from_journal(
    state: _RunState,
    observation: Observation,
    before_skill_ns: int,
) -> None:
    if state.journal is None:
        return
    try:
        rows = state.journal.list_receipts(state.run_id)
    except JournalError:
        return
    existing = {receipt.action_id for receipt in state.receipts}
    for row in rows:
        if row.id in existing:
            continue
        state.receipts.append(
            Receipt(
                action_id=row.id,
                run_id=row.run_id,
                seq=max(1, row.seq),
                step_index=max(0, row.seq - 1),
                op=row.op,
                lane=row.lane
                if row.lane in ("browser", "tool", "desktop")
                else observation.lane.value,
                target_ref=row.target_ref,
                state=row.state.value,
                effect="none",
                evidence_ref=row.check_ref,
                journal_receipt_id=row.id,
                check_ref=row.check_ref,
                started_ns=max(before_skill_ns, row.started_ns),
                ended_ns=row.ended_ns,
            )
        )


def _wrap_skill_local_provider(
    state: _RunState,
    provider: Callable[..., Any],
    *,
    kind: str,
    holder: dict[str, Any],
) -> Callable[..., Any]:
    def _credit_wait(wait_ns: int) -> None:
        if wait_ns <= 0:
            return
        executor = holder.get("executor")
        state.skill_wait_credit_ns += wait_ns
        if executor is not None and hasattr(executor, "_local_wait_credit_ns"):
            current = getattr(executor, "_local_wait_credit_ns", 0)
            if type(current) is int and current >= 0:
                executor._local_wait_credit_ns = current + wait_ns

    async def _bounded(*args: Any) -> Any:
        state.guard.check_wall(state.controller)
        now = state.now_ns()
        timeout_ns = int(getattr(state.ports, "approval_timeout_ns", 30_000_000_000))
        wall = state.guard.wall_deadline_ns
        approval_deadline = now + timeout_ns
        if wall <= approval_deadline:
            deadline = wall
            reason = "wall_limit_exceeded"
        else:
            deadline = approval_deadline
            reason = "approval_expired" if kind == "approval" else "confirmation_expired"
        state.guard.pause_active()
        try:
            try:
                value = await run_bounded(
                    defer_call(provider, *args),
                    clock=state.clock,
                    deadline_ns=deadline,
                    reason=reason,
                    controller=state.controller,
                    epoch=state.controller.epoch,
                )
            except StopRequested:
                raise
            except DeadlineExceeded as exc:
                _credit_wait(max(0, state.now_ns() - now))
                state.skill_wait_error = exc.reason
                if exc.reason == "wall_limit_exceeded":
                    state.wall_expired = True
                return None if kind == "approval" else False
            except Exception:
                _credit_wait(max(0, state.now_ns() - now))
                return None if kind == "approval" else False
            after = state.now_ns()
            _credit_wait(max(0, after - now))
            if after > wall:
                state.skill_wait_error = "wall_limit_exceeded"
                state.wall_expired = True
                return None if kind == "approval" else False
            if after >= deadline and after - now >= timeout_ns:
                state.skill_wait_error = (
                    "approval_expired" if kind == "approval" else "confirmation_expired"
                )
                return None if kind == "approval" else False
            return value
        finally:
            state.guard.resume_active()

    return _bounded


async def _run_skill(
    state: _RunState,
    command: ExplicitSkillCommand,
    observation: Observation,
) -> tuple[Any, int]:
    knowledge = getattr(state.ports, "knowledge", None)
    runtime = getattr(state.ports, "skill_runtime", None)
    if not isinstance(knowledge, KnowledgeRegistry):
        raise _ConfigError("skill execution requires ports.knowledge")
    if not isinstance(runtime, SkillRuntimeContext):
        raise _ConfigError("skill execution requires ports.skill_runtime")
    driver: Any = state.primary
    skill_driver_factory = getattr(state.ports, "skill_driver", None)
    if callable(skill_driver_factory):
        selected = skill_driver_factory(command.skill_name)
        if selected is not None:
            driver = selected
    # Enforce the primitive cap before the first skill side effect.
    active = None
    with contextlib.suppress(Exception):
        active = knowledge.active(
            state.scope, command.skill_name.split(".", 1)[0], command.skill_name
        )
    required_primitives = len(active.skill.steps) if active is not None else 1
    try:
        state.guard.ensure_primitives(required_primitives)
    except BudgetExceeded as exc:
        raise StepRefused("budget_exhausted", code=ErrorCode.BUDGET) from exc
    state.trace("skill")
    before_skill = state.now_ns()
    guard_driver = _SkillGuardDriver(
        driver,
        state,
        checkpoint=getattr(state.ports, "checkpoint", None),
    )
    approval_cb = getattr(state.ports, "approval_provider", None)
    confirmation_cb = getattr(state.ports, "confirmation_provider", None)
    provider_holder: dict[str, Any] = {}
    wrapped_approval = (
        _wrap_skill_local_provider(state, approval_cb, kind="approval", holder=provider_holder)
        if callable(approval_cb)
        else None
    )
    wrapped_confirmation = (
        _wrap_skill_local_provider(
            state, confirmation_cb, kind="confirmation", holder=provider_holder
        )
        if callable(confirmation_cb)
        else None
    )
    skill_executor = SkillExecutor(
        knowledge,
        runtime=runtime,
        driver=cast(Any, guard_driver),
        contract_registry=state.registry,
        controller=state.controller,
        clock=state.clock,
        authority=state.authority,
        journal=state.journal,
        approval_provider=wrapped_approval,
        confirmation_provider=wrapped_confirmation,
        write_reconciler=getattr(state.ports, "skill_reconciler", None),
    )
    provider_holder["executor"] = skill_executor
    approval_timeout_ns = int(getattr(state.ports, "approval_timeout_ns", 30_000_000_000))
    hard_wall_ns = max(0, int(getattr(state.ports, "hard_wall_ns", 600_000_000_000)))
    skill_executor._local_pause_budget_ns = max(0, min(2 * approval_timeout_ns, hard_wall_ns))
    # The global watchdog and inner wrappers enforce active budget; the outer
    # skill wait uses only the hard wall so approval pauses cannot spuriously
    # expire it while the active clock is paused.
    skill_deadline = state.guard.wall_deadline_ns
    skill_task: asyncio.Task[Any] = asyncio.create_task(
        defer_call(skill_executor.run, state.task, command=command)
    )
    (
        skill_value,
        skill_error,
        skill_interrupted,
        skill_expired,
    ) = await wait_issued_dispatch(
        skill_task,
        controller=state.controller,
        clock=state.clock,
        deadline_ns=skill_deadline,
        deadline_reason="wall_limit_exceeded",
        grace_s=1.0,
    )
    if skill_expired == "wall_limit_exceeded":
        state.wall_expired = True
    elif skill_expired == "budget_exhausted":
        state.budget_expired = True
    elif skill_expired is not None:
        state.skill_wait_error = skill_expired
    if skill_error is not None:
        _sync_receipts_from_journal(state, observation, before_skill)
        if isinstance(skill_error, StopRequested) or state.controller.stopped:
            if skill_expired is not None:
                raise StepCancelled(skill_expired) from skill_error
            raise StopRequested("stop_latched") from skill_error
        if isinstance(skill_error, asyncio.CancelledError):
            raise StepCancelled("cancelled") from skill_error
        if isinstance(skill_error, DeadlineExceeded):
            raise StepCancelled(skill_error.reason) from skill_error
        raise skill_error
    if skill_interrupted or state.controller.stopped:
        _sync_receipts_from_journal(state, observation, before_skill)
        if skill_expired is not None:
            raise StepCancelled(skill_expired)
        raise StopRequested("stop_latched")
    if not hasattr(skill_value, "receipts"):
        _sync_receipts_from_journal(state, observation, before_skill)
        raise StepCancelled("skill_cancelled")
    result = skill_value
    for step_receipt in result.receipts:
        receipt_state = step_receipt.state
        evidence_ref = step_receipt.evidence_ref
        check_ref = step_receipt.evidence_ref
        if state.journal is not None:
            with contextlib.suppress(JournalError):
                durable = state.journal.get_receipt(step_receipt.action_id)
                receipt_state = durable.state.value
                evidence_ref = durable.check_ref or evidence_ref
                check_ref = durable.check_ref or check_ref
        if receipt_state == "VERIFIED":
            verified_effect = guard_driver._resolved_effects.get(step_receipt.action_id)
            if verified_effect is not None and verified_effect not in state.verified_effects:
                state.verified_effects.append(verified_effect)
        state.receipts.append(
            Receipt(
                action_id=step_receipt.action_id,
                run_id=state.run_id,
                seq=len(state.receipts) + 1,
                step_index=step_receipt.step_index,
                op="invoke",
                lane=observation.lane.value,
                target_ref=step_receipt.action_id,
                state=receipt_state,
                result_status=step_receipt.result_status,
                result_code=step_receipt.result_code,
                effect=step_receipt.effect,
                evidence_ref=evidence_ref,
                intent_digest=step_receipt.intent_digest,
                journal_receipt_id=step_receipt.journal_receipt_id,
                check_ref=check_ref,
                started_ns=before_skill,
                ended_ns=state.now_ns(),
            )
        )
    return result, before_skill


def _skill_explicit_command(
    state: _RunState,
    skill_name: str,
    digest: str | None,
) -> ExplicitSkillCommand:
    return ExplicitSkillCommand(
        task_id=state.task.id,
        scope_id=state.scope.id,
        skill_name=skill_name,
        digest=digest,
    )


def _find_offered_candidate(state: _RunState, target_name: str) -> Any | None:
    matches = [candidate for candidate in state.offered_skills if candidate.name == target_name]
    if not matches:
        return None
    if len(matches) > 1:
        digests = {candidate.digest for candidate in matches}
        if len(digests) > 1:
            return None
    return matches[0]


def _repeats_verified_effect(
    state: _RunState,
    step: Step,
    observation: Observation,
) -> bool:
    if not state.verified_effects or step.op not in ACT_OPS:
        return False
    node_role: str | None = None
    node_label: str | None = None
    for node in observation.nodes:
        if node.ref == step.target:
            node_role = node.role
            node_label = node.label
            break
    for effect in state.verified_effects:
        if step.op.value != effect.op:
            continue
        # Node refs are reissued per observation, so a named control is compared
        # by what it is. The ref decides only when either side has no name.
        if effect.label and node_label:
            if node_role == effect.role and node_label == effect.label:
                return True
        elif step.target == effect.target:
            return True
    return False


async def _route_skill_result(
    state: _RunState,
    result: Any,
    *,
    before_skill_ns: int,
    skill_name: str,
    allow_replan: bool = False,
) -> tuple[TerminalStatus, str, tuple[str, ...], tuple[Verdict, ...]] | None:
    status = getattr(result, "status", None)
    if state.wall_expired:
        return TerminalStatus.CANCELLED, "wall_limit_exceeded", (), ()
    if state.budget_expired:
        return TerminalStatus.BLOCKED, "budget_exhausted", (), ()
    if state.controller.stopped:
        return TerminalStatus.CANCELLED, "stop_latched", (), ()
    wait_error = state.skill_wait_error
    if wait_error is not None:
        state.skill_wait_error = None
        if wait_error == "wall_limit_exceeded":
            state.wall_expired = True
            return TerminalStatus.CANCELLED, "wall_limit_exceeded", (), ()
        if wait_error == "budget_exhausted":
            state.budget_expired = True
            return TerminalStatus.BLOCKED, "budget_exhausted", (), ()
        unresolved = [
            receipt
            for receipt in state.receipts
            if receipt.state in ("ISSUING", "ACK", "UNCERTAIN", "BLOCKED")
        ]
        if unresolved and wait_error not in (
            "approval_expired",
            "confirmation_expired",
        ):
            return TerminalStatus.NEEDS_REVIEW, _safe_reason(wait_error), (), ()
        return TerminalStatus.BLOCKED, _safe_reason(wait_error), (), ()
    if status == SkillRunStatus.VERIFIED:
        status_t, reason, refs, verdicts = await _verify_after_skill_or_direct(
            state, not_before_ns=before_skill_ns, skill_name=skill_name
        )
        if status_t == TerminalStatus.VERIFIED:
            _capture_record_skill_result(state, result)
            return TerminalStatus.VERIFIED, "task_verified", refs, verdicts
        return status_t, reason, refs, verdicts
    if status in (SkillRunStatus.QUARANTINED, SkillRunStatus.RECONCILIATION_REQUIRED):
        # Do not fall back to planning until an independent reconciler proves resolution.
        reconciler = getattr(state.ports, "skill_reconciler", None)
        if callable(reconciler) and getattr(result, "reconciliation_required", False):
            knowledge = getattr(state.ports, "knowledge", None)
            runtime = getattr(state.ports, "skill_runtime", None)
            if isinstance(knowledge, KnowledgeRegistry) and isinstance(
                runtime, SkillRuntimeContext
            ):
                guard_driver = _SkillGuardDriver(state.primary, state, checkpoint=None)
                executor = SkillExecutor(
                    knowledge,
                    runtime=runtime,
                    driver=cast(Any, guard_driver),
                    contract_registry=state.registry,
                    controller=state.controller,
                    clock=state.clock,
                    authority=state.authority,
                    journal=state.journal,
                    write_reconciler=reconciler,
                )
                reconciled = await executor.reconcile(result, reconciler=reconciler)
                if reconciled.confirmed and getattr(
                    reconciled.result, "planner_fallback_allowed", False
                ):
                    return None
        diag = getattr(result, "diagnostic", None)
        reason = getattr(diag, "reason", None) or "skill_quarantined"
        return TerminalStatus.NEEDS_REVIEW, _safe_reason(reason), (), ()
    if status == SkillRunStatus.INTERRUPTED:
        return TerminalStatus.CANCELLED, "stop_latched", (), ()
    diag = getattr(result, "diagnostic", None)
    reason = _safe_reason(
        getattr(diag, "reason", None) or getattr(diag, "code", None) or "skill_refused"
    )
    if status == SkillRunStatus.TIMEOUT:
        return TerminalStatus.BLOCKED, "skill_timeout", (), ()
    if status == SkillRunStatus.DISABLED:
        result_digest = getattr(result, "digest", None)
        if isinstance(result_digest, str) and result_digest:
            state.disabled_skill_digests.add(result_digest)
        remaining = getattr(result, "remaining_goal", None)
        if allow_replan and isinstance(remaining, RemainingGoal):
            repeated = _record_failure(
                state,
                surface="skill",
                operation="run_skill",
                target=remaining.digest,
                check=remaining.reason,
                code=ErrorCode.STALE,
                reason=remaining.reason,
            )
            if repeated:
                return TerminalStatus.BLOCKED, "paused_repeated_failure", (), ()
            state.remaining_goal = remaining
            state.repair_trigger = "ambiguous_evidence"
            return None
        return TerminalStatus.BLOCKED, reason, (), ()
    if status == SkillRunStatus.BLOCKED:
        return TerminalStatus.BLOCKED, reason, (), ()
    return TerminalStatus.BLOCKED, reason, (), ()


async def _run_direct_route(
    state: _RunState,
    observation: Observation,
) -> tuple[TerminalStatus, str, tuple[str, ...], tuple[Verdict, ...]]:
    raw_steps = getattr(state.ports, "direct_steps", None)
    if raw_steps is not None:
        steps = list(raw_steps)
    else:
        direct = getattr(state.ports, "direct_step", None)
        steps = [direct] if direct is not None else []
    if not steps:
        return TerminalStatus.BLOCKED, "no_direct_step", (), ()
    for index, step in enumerate(steps):
        if not isinstance(step, Step):
            return TerminalStatus.FAILED, "invalid_direct_step", (), ()
        state.guard.check_wall(state.controller)
        current = await _observe_primary(state, reason="direct")
        is_last = index == len(steps) - 1
        template = ExecutionTemplate(
            step=step,
            after_checks=tuple(state.task.checks) if is_last else (),
            step_index=index,
        )
        try:
            outcomes = await state.executor.execute_batch([template], current)
        except StepRefused as exc:
            return _terminal_from_refusal(state, exc, observation=current)
        except StepCancelled as exc:
            if exc.receipt is not None:
                state.receipts.append(exc.receipt)
            return TerminalStatus.CANCELLED, exc.reason, (), ()
        for outcome in outcomes:
            state.receipts.append(outcome.receipt)
            if outcome.cancelled:
                return TerminalStatus.CANCELLED, outcome.reason, (), ()
            if (
                outcome.needs_review
                or outcome.uncertain
                or outcome.receipt.state in ("UNCERTAIN", "BLOCKED")
            ):
                return TerminalStatus.NEEDS_REVIEW, outcome.reason, (), ()
            if outcome.error_code is not None or outcome.receipt.state != "VERIFIED":
                if outcome.error_code == ErrorCode.BUDGET.value:
                    return TerminalStatus.BLOCKED, "budget_exhausted", (), ()
                if outcome.error_code == ErrorCode.INTERRUPTED.value:
                    return TerminalStatus.CANCELLED, "stop_latched", (), ()
                return (
                    TerminalStatus.BLOCKED,
                    outcome.reason or outcome.error_code or "action_refused",
                    (),
                    (),
                )
            if outcome.verification is not None and outcome.verification.verdicts:
                state.verdicts.extend(outcome.verification.verdicts)
            if outcome.result is not None:
                state.dispatches += 1
            state.last_dispatch_started_ns = max(
                state.last_dispatch_started_ns, outcome.receipt.started_ns
            )
        _capture_record_batch(state, [step], current, outcomes)
    verdicts = tuple(state.verdicts)
    if not state.task.checks:
        return TerminalStatus.BLOCKED, "missing_verifiable_goal", (), verdicts
    return await _verify_after_skill_or_direct(
        state, not_before_ns=max(1, state.last_dispatch_started_ns or state.now_ns())
    )


def _terminal_from_refusal(
    state: _RunState,
    exc: StepRefused,
    *,
    observation: Observation | None = None,
) -> tuple[TerminalStatus, str, tuple[str, ...], tuple[Verdict, ...]]:
    del observation
    if exc.code == ErrorCode.BUDGET:
        return TerminalStatus.BLOCKED, "budget_exhausted", (), ()
    if exc.code == ErrorCode.INTERRUPTED:
        return TerminalStatus.CANCELLED, "stop_latched", (), ()
    return TerminalStatus.BLOCKED, _safe_reason(exc.reason), (), ()


def _batch_terminal(
    state: _RunState,
    outcomes: Sequence[DispatchOutcome],
    *,
    surface: str,
) -> tuple[TerminalStatus, str, bool]:
    """Inspect batch outcomes; returns status/reason/should_replan."""
    for outcome in outcomes:
        state.receipts.append(outcome.receipt)
        if outcome.verification is not None and outcome.verification.verdicts:
            state.verdicts.extend(outcome.verification.verdicts)
        if outcome.result is not None:
            state.dispatches += 1
        if outcome.receipt.state == "VERIFIED":
            state.last_dispatch_started_ns = max(
                state.last_dispatch_started_ns, outcome.receipt.started_ns
            )
        if outcome.cancelled:
            return TerminalStatus.CANCELLED, outcome.reason, False
        if (
            outcome.needs_review
            or outcome.uncertain
            or outcome.receipt.state in ("UNCERTAIN", "BLOCKED")
        ):
            return TerminalStatus.NEEDS_REVIEW, outcome.reason, False
        error = outcome.error_code
        if error == ErrorCode.INTERRUPTED.value:
            return TerminalStatus.CANCELLED, "stop_latched", False
        if error == ErrorCode.BUDGET.value:
            return TerminalStatus.BLOCKED, "budget_exhausted", False
        if error in (ErrorCode.STALE.value, ErrorCode.AMBIGUOUS.value):
            repeated = _record_failure(
                state,
                surface=surface,
                operation=outcome.receipt.op,
                target=outcome.receipt.target_ref,
                check=outcome.reason,
                code=ErrorCode(error) if error in {c.value for c in ErrorCode} else ErrorCode.STALE,
                reason="stale_or_ambiguous",
            )
            if repeated:
                return TerminalStatus.BLOCKED, "paused_repeated_failure", False
            state.repair_trigger = "ambiguous_evidence"
            return TerminalStatus.BLOCKED, "fresh_read_required", True
        if outcome.result is not None and outcome.result.status == ResultStatus.REFUSED:
            code = outcome.result.code
            if code in (ErrorCode.STALE, ErrorCode.AMBIGUOUS):
                repeated = _record_failure(
                    state,
                    surface=surface,
                    operation=outcome.receipt.op,
                    target=outcome.receipt.target_ref,
                    check=outcome.reason,
                    code=code,
                    reason="stale_or_ambiguous",
                )
                if repeated:
                    return TerminalStatus.BLOCKED, "paused_repeated_failure", False
                state.repair_trigger = "ambiguous_evidence"
                return TerminalStatus.BLOCKED, "fresh_read_required", True
            if code == ErrorCode.BUDGET:
                return TerminalStatus.BLOCKED, "budget_exhausted", False
            return TerminalStatus.BLOCKED, _safe_reason(outcome.reason or code.value), False
        if outcome.receipt.state == "FAILED":
            check_id = outcome.reason or "verification_failed"
            repeated = _record_failure(
                state,
                surface=surface,
                operation=outcome.receipt.op,
                target=outcome.receipt.target_ref,
                check=check_id,
                code=ErrorCode.MISMATCH,
                reason="verification_failed",
            )
            if repeated:
                return TerminalStatus.BLOCKED, "paused_repeated_failure", False
            state.repair_trigger = "failed_verification"
            return TerminalStatus.BLOCKED, "verification_failed", True
        if outcome.receipt.state != "VERIFIED" and outcome.result is not None:
            return TerminalStatus.BLOCKED, outcome.reason or "action_refused", False
    return TerminalStatus.VERIFIED, "ok", False


async def _run_planner_loop(
    state: _RunState,
) -> tuple[
    TerminalStatus, str, tuple[str, ...], tuple[Verdict, ...], str | None, SkillRunResult | None
]:
    planner = _planner_factory(state)
    if planner is None:
        return TerminalStatus.BLOCKED, "planner_unavailable", (), (), None, None
    observation: Observation | None = None
    cycles = 0
    while cycles < state.max_cycles:
        cycles += 1
        state.guard.check_wall(state.controller)
        state.controller.require_active(state.controller.epoch)
        try:
            observation = await _observe_primary(state, reason="planner")
        except StepCancelled as exc:
            return TerminalStatus.CANCELLED, exc.reason, (), (), None, None
        except StopRequested:
            return TerminalStatus.CANCELLED, "stop_latched", (), (), None, None
        except DeadlineExceeded:
            raise
        except Exception:
            return TerminalStatus.FAILED, "observation_unavailable", (), (), None, None
        try:
            context = _make_planner_context(state, observation, repair_trigger=state.repair_trigger)
        except (PlannerContextError, Exception) as exc:
            del exc
            return TerminalStatus.FAILED, "planner_context_invalid", (), (), None, None
        planner_deadline = min(
            state.guard.wall_deadline_ns,
            state.now_ns() + max(1, state.guard.remaining_active_ns()),
        )
        try:
            proposal = await _call_planner(state, planner, context, deadline_ns=planner_deadline)
        except StepCancelled as exc:
            return TerminalStatus.CANCELLED, exc.reason, (), (), None, None
        except StopRequested:
            return TerminalStatus.CANCELLED, "stop_latched", (), (), None, None
        except PlannerRefusalError:
            return TerminalStatus.BLOCKED, "provider_refusal", (), (), None, None
        except PlannerPausedError:
            return TerminalStatus.BLOCKED, "planner_paused", (), (), None, None
        except PlannerBudgetError:
            return TerminalStatus.BLOCKED, "budget_exhausted", (), (), None, None
        except PlannerCredentialError:
            return TerminalStatus.BLOCKED, "provider_credentials_unavailable", (), (), None, None
        except PlannerClosedError:
            return TerminalStatus.FAILED, "planner_closed", (), (), None, None
        except PlannerProviderError as exc:
            code = getattr(exc, "code", ErrorCode.UNAVAILABLE)
            reason = _safe_reason(getattr(exc, "reason_code", None) or getattr(code, "value", code))
            return TerminalStatus.FAILED, f"planner_{reason}", (), (), None, None
        except StepRefused as exc:
            if exc.code == ErrorCode.BUDGET:
                return TerminalStatus.BLOCKED, "budget_exhausted", (), (), None, None
            return TerminalStatus.BLOCKED, _safe_reason(exc.reason), (), (), None, None
        except DeadlineExceeded:
            raise
        except UnavailableError:
            return TerminalStatus.FAILED, "planner_unavailable", (), (), None, None
        except Exception:
            return TerminalStatus.FAILED, "planner_error", (), (), None, None
        if state.controller.stopped:
            return TerminalStatus.CANCELLED, "stop_latched", (), (), None, None
        try:
            validate_proposal_against_context(proposal, context)
        except StaleObservationError:
            repeated = _record_failure(
                state,
                surface=observation.surface,
                operation="proposal",
                target=proposal.observation,
                check="stale_observation",
                code=ErrorCode.STALE,
                reason="stale_observation",
            )
            if repeated:
                return TerminalStatus.BLOCKED, "paused_repeated_failure", (), (), None, None
            state.repair_trigger = "ambiguous_evidence"
            state.previous_failure = PreviousFailure(
                code=ErrorCode.STALE.value, reason="stale_observation", attempt=1
            )
            continue
        except (PlannerContextError, ContractError, DeskAgentError) as exc:
            del exc
            repeated = _record_failure(
                state,
                surface=observation.surface,
                operation="proposal",
                target="proposal",
                check="invalid_proposal",
                code=ErrorCode.INVALID,
                reason="invalid_proposal",
            )
            if repeated:
                return TerminalStatus.BLOCKED, "paused_repeated_failure", (), (), None, None
            state.previous_failure = PreviousFailure(
                code=ErrorCode.INVALID.value, reason="invalid_proposal", attempt=1
            )
            state.repair_trigger = None
            continue
        mode = proposal.mode
        if mode.value == "clarify":
            return (
                TerminalStatus.BLOCKED,
                "clarification_required",
                (),
                (),
                _safe_clarification(proposal.message),
                None,
            )
        if mode.value == "finish":
            if not state.task.checks:
                return TerminalStatus.BLOCKED, "missing_verifiable_goal", (), (), None, None
            pre_step_verdicts = tuple(state.verdicts)
            verification = await _final_verify(
                state,
                not_before_ns=max(observation.observed_ns, state.last_dispatch_started_ns),
            )
            if verification.ok:
                state.verdicts.extend(verification.verdicts)
                return (
                    TerminalStatus.VERIFIED,
                    "task_verified",
                    verification.evidence_refs,
                    verification.verdicts,
                    None,
                    None,
                )
            state.verdicts.extend(verification.verdicts)
            state.repair_trigger = "failed_verification"
            state.previous_failure = PreviousFailure(
                code=ErrorCode.MISMATCH.value,
                reason=_safe_reason(verification.reason or "verification_failed"),
                attempt=2 if state.finish_repair_used else 1,
            )
            if state.finish_repair_used:
                return (
                    TerminalStatus.BLOCKED,
                    "verification_failed",
                    verification.evidence_refs,
                    verification.verdicts,
                    None,
                    None,
                )
            state.finish_repair_used = True
            del pre_step_verdicts
            continue
        if mode.value == "observe":
            template = ExecutionTemplate(step=proposal.steps[0], step_index=0)
            try:
                outcomes = await state.executor.execute_batch([template], observation)
            except StepRefused as exc:
                status, reason, _, _ = _terminal_from_refusal(state, exc)
                if reason == "fresh_read_required":
                    state.repair_trigger = "ambiguous_evidence"
                    continue
                return status, reason, (), (), None, None
            except StepCancelled as exc:
                if exc.receipt is not None:
                    state.receipts.append(exc.receipt)
                return TerminalStatus.CANCELLED, exc.reason, (), (), None, None
            status, reason, replan = _batch_terminal(state, outcomes, surface=observation.surface)
            if status == TerminalStatus.VERIFIED:
                _capture_record_batch(state, [proposal.steps[0]], observation, outcomes)
                continue
            _capture_mark_ineligible(state, "batch_not_verified")
            if replan:
                continue
            return status, reason, (), tuple(state.verdicts), None, None
        if mode.value == "skill":
            step = proposal.steps[0]
            candidate = _find_offered_candidate(state, step.target)
            if candidate is None or candidate.digest in state.disabled_skill_digests:
                # Direct explicit skill target must be offered by trusted matching
                # and must not reuse a digest already disabled in this run.
                repeated = _record_failure(
                    state,
                    surface=observation.surface,
                    operation="run_skill",
                    target=step.target,
                    check="skill_not_offered",
                    code=ErrorCode.REFUSAL,
                    reason="skill_not_offered",
                )
                if repeated:
                    return TerminalStatus.BLOCKED, "paused_repeated_failure", (), (), None, None
                state.previous_failure = PreviousFailure(
                    code=ErrorCode.REFUSAL.value,
                    reason="skill_not_offered",
                    target_ref=step.target if is_resource_ref(step.target) else None,
                )
                continue
            command = _skill_explicit_command(state, candidate.name, candidate.digest)
            try:
                result, before_skill = await _run_skill(state, command, observation)
            except StepRefused as exc:
                status, reason, _, _ = _terminal_from_refusal(state, exc)
                if reason == "fresh_read_required":
                    state.repair_trigger = "ambiguous_evidence"
                    continue
                return status, reason, (), (), None, None
            except StepCancelled as exc:
                return TerminalStatus.CANCELLED, exc.reason, (), (), None, None
            except StopRequested:
                return TerminalStatus.CANCELLED, "stop_latched", (), (), None, None
            except DeadlineExceeded:
                raise
            except Exception:
                return TerminalStatus.FAILED, "skill_execution_failed", (), (), None, None
            routed = await _route_skill_result(
                state,
                result,
                before_skill_ns=before_skill,
                skill_name=candidate.name,
                allow_replan=True,
            )
            if routed is None:
                _capture_mark_ineligible(state, "skill_not_verified")
                continue
            status, reason, refs, verdicts = routed
            if status != TerminalStatus.VERIFIED:
                _capture_mark_ineligible(state, "skill_not_verified")
            return status, reason, refs, verdicts, None, result
        if mode.value == "act":
            repeated_step = next(
                (
                    step
                    for step in proposal.steps
                    if _repeats_verified_effect(state, step, observation)
                ),
                None,
            )
            if repeated_step is not None:
                repeated = _record_failure(
                    state,
                    surface=observation.surface,
                    operation=repeated_step.op.value,
                    target=repeated_step.target,
                    check="duplicate_verified_effect",
                    code=ErrorCode.REFUSAL,
                    reason="duplicate_verified_effect",
                )
                if repeated:
                    return (
                        TerminalStatus.BLOCKED,
                        "paused_repeated_failure",
                        (),
                        tuple(state.verdicts),
                        None,
                        None,
                    )
                state.repair_trigger = None
                continue
            templates = [
                ExecutionTemplate(
                    step=step,
                    after_checks=tuple(state.task.checks),
                    step_index=index,
                )
                for index, step in enumerate(proposal.steps)
            ]
            surface_key = observation.surface
            try:
                outcomes = await state.executor.execute_batch(templates, observation)
            except StepRefused as exc:
                status, reason, _, _ = _terminal_from_refusal(state, exc)
                if reason == "fresh_read_required":
                    state.repair_trigger = "ambiguous_evidence"
                    continue
                if exc.code in (ErrorCode.STALE, ErrorCode.AMBIGUOUS):
                    repeated = _record_failure(
                        state,
                        surface=surface_key,
                        operation=proposal.steps[0].op.value,
                        target=proposal.steps[0].target,
                        check=exc.reason,
                        code=exc.code,
                        reason=exc.reason,
                    )
                    if repeated:
                        return TerminalStatus.BLOCKED, "paused_repeated_failure", (), (), None, None
                    state.repair_trigger = "ambiguous_evidence"
                    continue
                return status, reason, (), (), None, None
            except StepCancelled as exc:
                if exc.receipt is not None:
                    state.receipts.append(exc.receipt)
                return TerminalStatus.CANCELLED, exc.reason, (), (), None, None
            status, reason, replan = _batch_terminal(state, outcomes, surface=surface_key)
            if status == TerminalStatus.VERIFIED:
                _capture_record_batch(state, proposal.steps, observation, outcomes)
                continue
            _capture_mark_ineligible(state, "batch_not_verified")
            if replan:
                continue
            return status, reason, (), tuple(state.verdicts), None, None
        return TerminalStatus.BLOCKED, "unsupported_proposal_mode", (), (), None, None
    return TerminalStatus.BLOCKED, "loop_exhausted", (), (), None, None


async def _run_explicit_skill_route(
    state: _RunState,
    command: ExplicitSkillCommand,
) -> tuple[TerminalStatus, str, tuple[str, ...], tuple[Verdict, ...], SkillRunResult | None]:
    current = await _observe_primary(state, reason="skill")
    try:
        result, before_skill = await _run_skill(state, command, current)
    except StepRefused as exc:
        status, reason, _, _ = _terminal_from_refusal(state, exc)
        return status, reason, (), (), None
    except StepCancelled as exc:
        return TerminalStatus.CANCELLED, exc.reason, (), (), None
    except StopRequested:
        return TerminalStatus.CANCELLED, "stop_latched", (), (), None
    routed = await _route_skill_result(
        state,
        result,
        before_skill_ns=before_skill,
        skill_name=command.skill_name,
        allow_replan=False,
    )
    if routed is None:
        return TerminalStatus.NEEDS_REVIEW, "skill_reconciliation_required", (), (), result
    status, reason, refs, verdicts = routed
    return status, reason, refs, verdicts, result


async def _apply_prechecks(
    state: _RunState,
) -> tuple[TerminalStatus, str] | None:
    reason = _validate_trusted_checks(state)
    if reason is not None:
        return TerminalStatus.BLOCKED, reason
    profile_check = getattr(state.ports, "profile_check", None)
    precheck_deadline, precheck_reason = _state_deadline(state, reason="precheck_timeout")
    if callable(profile_check):
        try:
            ok = await run_bounded(
                defer_call(profile_check, state.task),
                clock=state.clock,
                deadline_ns=precheck_deadline,
                reason=precheck_reason,
                controller=state.controller,
                epoch=state.controller.epoch,
            )
        except StopRequested:
            raise
        except DeadlineExceeded as exc:
            if exc.reason == "wall_limit_exceeded":
                state.wall_expired = True
                return TerminalStatus.CANCELLED, "wall_limit_exceeded"
            if exc.reason == "budget_exhausted":
                state.budget_expired = True
                return TerminalStatus.BLOCKED, "budget_exhausted"
            return TerminalStatus.BLOCKED, _safe_reason(exc.reason)
        except Exception:
            ok = False
        if ok is not True:
            return TerminalStatus.BLOCKED, "unknown_profile"
    elif not _profile_matches_task(state.ports, state.primary, state.task):
        return TerminalStatus.BLOCKED, "unknown_profile"
    capabilities_check = getattr(state.ports, "capabilities_check", None)
    if callable(capabilities_check):
        try:
            ok = await run_bounded(
                _maybe_await(capabilities_check(state.task, state.scope, state.primary)),
                clock=state.clock,
                deadline_ns=precheck_deadline,
                reason=precheck_reason,
                controller=state.controller,
                epoch=state.controller.epoch,
            )
        except StopRequested:
            raise
        except DeadlineExceeded as exc:
            if exc.reason == "wall_limit_exceeded":
                state.wall_expired = True
                return TerminalStatus.CANCELLED, "wall_limit_exceeded"
            if exc.reason == "budget_exhausted":
                state.budget_expired = True
                return TerminalStatus.BLOCKED, "budget_exhausted"
            return TerminalStatus.BLOCKED, _safe_reason(exc.reason)
        except Exception:
            ok = False
        if ok is not True:
            return TerminalStatus.BLOCKED, "capabilities_unavailable"
    return None


async def run(task: Task, ports: RuntimePorts, stop: Any | None = None) -> RunReport:
    """Run one task through the unified serialized controller."""
    task_id = str(getattr(task, "id", "invalid"))
    run_id = getattr(ports, "run_id", None)
    lease: SessionLease | None = None
    owns_lease = False
    lease_claim_owner: str | None = None
    state: _RunState | None = None
    watchdog_task: asyncio.Task[Any] | None = None
    previous_executor: Any = None
    clock: Clock | None = None
    controller: StopController | None = None
    try:
        try:
            clock, controller, authority, journal, driver_owns, registry, drivers, primary = (
                build_controller_config(task, ports, stop)
            )
        except _ConfigError as exc:
            snapshot_id = str(run_id or new_uuid4())
            return RunReport(
                run_id=snapshot_id,
                task_id=task_id,
                status=TerminalStatus.FAILED,
                reason=_safe_reason(str(exc) or "configuration_error"),
            )
        state_lease_path = getattr(ports, "lease_path", None)
        provided_lease = getattr(ports, "lease", None)
        if isinstance(provided_lease, SessionLease):
            lease = provided_lease
            owns_lease = False
        else:
            try:
                lease = acquire_session_lock(state_lease_path, owner="controller")
                owns_lease = True
            except SessionLockedError:
                return RunReport(
                    run_id=str(run_id or new_uuid4()),
                    task_id=task_id,
                    status=TerminalStatus.BLOCKED,
                    reason="session_locked",
                )
            except SessionLeaseError:
                return RunReport(
                    run_id=str(run_id or new_uuid4()),
                    task_id=task_id,
                    status=TerminalStatus.FAILED,
                    reason="session_lock_unavailable",
                )
        claim_token = f"controller:{run_id or new_uuid4()}:{new_uuid4()}"
        try:
            lease.claim(claim_token)
            lease_claim_owner = claim_token
        except SessionLockedError:
            if owns_lease:
                with contextlib.suppress(Exception):
                    lease.release()
            return RunReport(
                run_id=str(run_id or lease.token),
                task_id=task_id,
                status=TerminalStatus.BLOCKED,
                reason="session_locked",
            )
        except SessionLeaseError:
            if owns_lease:
                with contextlib.suppress(Exception):
                    lease.release()
            return RunReport(
                run_id=str(run_id or lease.token),
                task_id=task_id,
                status=TerminalStatus.FAILED,
                reason="session_lock_unavailable",
            )
        tracker = getattr(ports, "budget", None)
        if tracker is None:
            tracker = (
                journal.budget
                if journal is not None
                else BudgetTracker(getattr(ports, "budget_caps", None), mono_ns=clock.now_ns)
            )
        initial_run_id = str(run_id or getattr(primary, "run_id", None) or new_uuid4())
        guard = _make_budget_guard(ports, clock, tracker, initial_run_id, task)
        timings = TimingRecorder(clock.now_ns, journal=None, run_id=initial_run_id)
        event_bus = getattr(ports, "event_bus", None)
        if event_bus is None:
            event_bus = BoundedEventBus(clock=clock)
        executor = Executor(
            task,
            ports.scope,
            primary,
            registry=registry,
            controller=controller,
            authority=authority,
            clock=clock,
            journal=journal,
            driver_owns_journal=driver_owns,
            budget=tracker,
            budget_guard=guard,
            run_id=initial_run_id,
            surface_provider=getattr(ports, "surface_provider", None),
            frame_provider=getattr(ports, "frame_provider", None),
            approval_provider=getattr(ports, "approval_provider", None),
            confirmation_provider=getattr(ports, "confirmation_provider", None),
            grant_provider=getattr(ports, "grant_provider", None),
            predispatch_check=getattr(ports, "predispatch_check", None),
            driver_for_step=_driver_for_step_factory(
                ports, ports.scope, drivers, primary, guard, clock, controller
            ),
            driver_for_check=_driver_for_check_factory(ports, drivers, primary),
            navigation_predicate=getattr(ports, "navigation_predicate", None),
            reconciler=getattr(ports, "reconciler", None),
            event_bus=event_bus,
            sleep=getattr(ports, "sleep", None),
            timings=timings,
            checkpoint=getattr(ports, "checkpoint", None),
            verify_wait_ns=int(getattr(ports, "verify_wait_ns", None) or VERIFY_WAIT_NS),
            navigation_wait_ns=int(
                getattr(ports, "navigation_wait_ns", None) or NAVIGATION_WAIT_NS
            ),
            approval_timeout_ns=int(getattr(ports, "approval_timeout_ns", 30_000_000_000)),
        )
        state = _RunState(
            task=task,
            scope=ports.scope,
            ports=ports,
            clock=clock,
            controller=controller,
            authority=authority,
            journal=journal,
            driver_owns_journal=driver_owns,
            registry=registry if isinstance(registry, CompositeRegistry) else None,
            drivers=drivers,
            primary=primary,
            run_id=initial_run_id,
            executor=executor,
            guard=guard,
            timings=timings,
            max_cycles=int(getattr(ports, "max_cycles", 16)),
        )
        previous_executor = set_current_executor(executor)
        state.trace("stop")
        controller.require_active()
        watchdog_task = asyncio.create_task(_run_deadline_watchdog(state))

        async def checkpoint_cb(name: str) -> None:
            state.trace(name)
            if state.ports.checkpoint is not None:
                result = state.ports.checkpoint(name)
                if inspect.isawaitable(result):
                    await result
            controller.require_active()
            guard.check_wall(controller)

        executor.checkpoint_cb = checkpoint_cb
        # Also honor an external StopToken passed alongside a concrete driver.
        external_stop = stop if stop is not None and not isinstance(stop, StopController) else None

        async def external_checkpoint(name: str) -> None:
            if external_stop is not None:
                checker = getattr(external_stop, "check", None)
                if callable(checker):
                    try:
                        checker(controller.epoch)
                    except StopRequested:
                        controller.trip(StopReason.OTHER)
                        raise StepCancelled("stop_latched") from None
            await checkpoint_cb(name)

        executor.checkpoint_cb = external_checkpoint

        # 1. Reconcile unresolved receipts before any new mutation.
        state.trace("recover")
        if journal is not None:

            def _recovery_reconciler(receipt: JournalReceipt) -> Any:
                if driver_owns:
                    reconcile_fn = _driver_getattr(primary, "reconcile")
                    if callable(reconcile_fn):
                        try:
                            return reconcile_fn(receipt.id)
                        except Exception:
                            return None
                explicit = getattr(ports, "recovery_reconciler", None)
                if callable(explicit):
                    try:
                        return explicit(receipt)
                    except Exception:
                        return None
                return None

            recovery = recover_with_report(
                ports.scope,
                journal=journal,
                reconciler=_recovery_reconciler,
                reconcilers=getattr(ports, "reconcilers", None),
                stop=controller,
            )
            if recovery.issues:
                state.trace("recovery_blocked")
                return _report_from_state(
                    state,
                    status=TerminalStatus.NEEDS_REVIEW,
                    reason="unresolved_receipts",
                    issues=recovery.issues,
                )
        # 2. Trusted task/profile/capability prechecks.
        state.trace("checks")
        precheck = await _apply_prechecks(state)
        if precheck is not None:
            return _report_from_state(state, status=precheck[0], reason=precheck[1])
        # 3. Observe narrow surface; adopt driver run identity.
        state.trace("observe")
        try:
            observation = await _observe_primary(state, reason="initial")
        except StepCancelled:
            return _report_from_state(state, status=TerminalStatus.CANCELLED, reason="stop_latched")
        except StopRequested:
            return _report_from_state(state, status=TerminalStatus.CANCELLED, reason="stop_latched")
        except DeadlineExceeded:
            raise
        except Exception:
            return _report_from_state(
                state, status=TerminalStatus.BLOCKED, reason="observation_unavailable"
            )
        # 4. Already-satisfied task => verified no-op with zero provider calls.
        if state.task.checks:
            noop = await _final_verify(
                state, not_before_ns=observation.observed_ns, attempt_once=True
            )
            if noop.ok:
                state.verdicts.extend(noop.verdicts)
                return _report_from_state(
                    state,
                    status=TerminalStatus.VERIFIED,
                    reason="verified_noop",
                    evidence_refs=noop.evidence_refs,
                    verdicts=noop.verdicts,
                    noop=True,
                )
        # 5. Routing: direct typed operation, explicit skill, otherwise planner.
        explicit = getattr(ports, "explicit_skill", None)
        direct = getattr(ports, "direct_step", None)
        direct_steps = getattr(ports, "direct_steps", None)
        if direct is not None or direct_steps:
            status, reason, refs, verdicts = await _run_direct_route(state, observation)
            return _report_from_state(
                state,
                status=status,
                reason=reason,
                evidence_refs=refs,
                verdicts=verdicts,
            )
        if isinstance(explicit, ExplicitSkillCommand):
            status, reason, refs, verdicts, skill_result = await _run_explicit_skill_route(
                state, explicit
            )
            remaining_goal = (
                getattr(skill_result, "remaining_goal", None)
                if isinstance(getattr(skill_result, "remaining_goal", None), RemainingGoal)
                else None
            )
            return _report_from_state(
                state,
                status=status,
                reason=reason,
                evidence_refs=refs,
                verdicts=verdicts,
                skill=explicit.skill_name,
                remaining_goal=remaining_goal,
            )
        if explicit is not None:
            return _report_from_state(
                state, status=TerminalStatus.BLOCKED, reason="explicit_command_required"
            )
        (
            status,
            reason,
            refs,
            verdicts,
            clarification,
            skill_result,
        ) = await _run_planner_loop(state)
        skill_name = getattr(skill_result, "skill_name", None) if skill_result is not None else None
        planner_remaining = (
            getattr(skill_result, "remaining_goal", None)
            if status != TerminalStatus.VERIFIED
            and isinstance(getattr(skill_result, "remaining_goal", None), RemainingGoal)
            else None
        )
        return _report_from_state(
            state,
            status=status,
            reason=reason,
            evidence_refs=refs,
            verdicts=verdicts,
            clarification=clarification,
            skill=skill_name if isinstance(skill_name, str) else None,
            remaining_goal=planner_remaining,
        )
    except DeadlineExceeded as exc:
        if state is not None:
            status_d, reason_d = _deadline_terminal(exc)
            if state.wall_expired:
                status_d, reason_d = TerminalStatus.CANCELLED, "wall_limit_exceeded"
            elif state.budget_expired:
                status_d, reason_d = TerminalStatus.BLOCKED, "budget_exhausted"
            return _report_from_state(state, status=status_d, reason=reason_d)
        return RunReport(
            run_id=str(run_id or new_uuid4()),
            task_id=task_id,
            status=TerminalStatus.BLOCKED,
            reason=_deadline_terminal(exc)[1],
        )
    except StepCancelled as exc:
        if state is not None:
            return _report_from_state(state, status=TerminalStatus.CANCELLED, reason=exc.reason)
        return RunReport(
            run_id=str(run_id or new_uuid4()),
            task_id=task_id,
            status=TerminalStatus.CANCELLED,
            reason=exc.reason,
        )
    except StepRefused as exc:
        if state is not None:
            reason = "budget_exhausted" if exc.code == ErrorCode.BUDGET else exc.reason
            return _report_from_state(state, status=TerminalStatus.BLOCKED, reason=reason)
        return RunReport(
            run_id=str(run_id or new_uuid4()),
            task_id=task_id,
            status=TerminalStatus.BLOCKED,
            reason=exc.reason,
        )
    except StopRequested:
        if state is not None:
            return _report_from_state(state, status=TerminalStatus.CANCELLED, reason="stop_latched")
        return RunReport(
            run_id=str(run_id or new_uuid4()),
            task_id=task_id,
            status=TerminalStatus.CANCELLED,
            reason="stop_latched",
        )
    except RunWallLimitExceeded:
        if state is not None:
            return _report_from_state(
                state, status=TerminalStatus.CANCELLED, reason="wall_limit_exceeded"
            )
        return RunReport(
            run_id=str(run_id or new_uuid4()),
            task_id=task_id,
            status=TerminalStatus.CANCELLED,
            reason="wall_limit_exceeded",
        )
    except BudgetExceeded:
        if state is not None:
            return _report_from_state(
                state, status=TerminalStatus.BLOCKED, reason="budget_exhausted"
            )
        return RunReport(
            run_id=str(run_id or new_uuid4()),
            task_id=task_id,
            status=TerminalStatus.BLOCKED,
            reason="budget_exhausted",
        )
    except asyncio.CancelledError:
        if controller is not None:
            with contextlib.suppress(Exception):
                controller.trip(StopReason.OPERATOR)
        if state is not None:
            return _report_from_state(state, status=TerminalStatus.CANCELLED, reason="cancelled")
        return RunReport(
            run_id=str(run_id or new_uuid4()),
            task_id=task_id,
            status=TerminalStatus.CANCELLED,
            reason="cancelled",
        )
    except Exception:
        if state is not None:
            return _report_from_state(
                state, status=TerminalStatus.FAILED, reason="controller_error"
            )
        return RunReport(
            run_id=str(run_id or new_uuid4()),
            task_id=task_id,
            status=TerminalStatus.FAILED,
            reason="controller_error",
        )
    finally:
        if watchdog_task is not None:
            if not watchdog_task.done():
                watchdog_task.cancel()
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(asyncio.shield(watchdog_task), timeout=0.25)
            if not watchdog_task.done():
                watchdog_task.add_done_callback(
                    lambda done: done.exception() if not done.cancelled() else None
                )
        if state is not None:
            with contextlib.suppress(Exception):
                if state.journal is not None:
                    status_final = state.terminal_status or TerminalStatus.FAILED
                    run_state, terminal_code = _terminal_journal_fields(status_final)
                    if state.terminal_run_state is not None and state.terminal_code is not None:
                        run_state = state.terminal_run_state
                        terminal_code = state.terminal_code
                    state.journal.ensure_run(
                        state.run_id,
                        state.scope,
                        profile=state.task.profile,
                        policy_rev=0,
                        epoch=state.controller.epoch,
                    )
                    state.journal.finish_run(
                        state.run_id, state=run_state, terminal_code=terminal_code
                    )
        set_current_executor(previous_executor)
        if lease is not None:
            if lease_claim_owner is not None:
                with contextlib.suppress(Exception):
                    lease.release_claim(lease_claim_owner)
            if owns_lease:
                with contextlib.suppress(Exception):
                    lease.release()
