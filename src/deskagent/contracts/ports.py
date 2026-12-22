"""Runtime ports and deterministic in-memory fakes.

The protocols are intentionally small and async-friendly. ``FakeRegistry``,
``FakePlanner``, ``FakeDriver``, ``FakeClock`` and ``FakeStopToken`` are
offline stand-ins that record ordered calls and never touch a display,
network or credential store. Optional real drivers belong behind factories
in later tickets, not at import time here.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from .actions import (
    Effect,
    Intent,
    Proposal,
    Result,
    ResultEffect,
    ResultStatus,
    Step,
    StepOp,
    default_effect_for_op,
    resolve_intent,
)
from .errors import (
    ContractError,
    ErrorCode,
    MismatchError,
    StopRequested,
    UnavailableError,
)
from .types import (
    Check,
    Frame,
    Observation,
    Scope,
    Task,
    Verdict,
    is_opaque_id,
    new_uuid4,
)

__all__ = [
    "CallEntry",
    "Clock",
    "Driver",
    "FakeClock",
    "FakeDriver",
    "FakePlanner",
    "FakeRegistry",
    "FakeStopToken",
    "Permit",
    "Planner",
    "Recorder",
    "RegisteredSpec",
    "Registry",
    "StopToken",
]

# Ticket 03 owns the concrete one-shot permit; ticket 01 keeps the port generic.
Permit = object


@dataclass(frozen=True)
class CallEntry:
    """One ordered method call recorded by a fake."""

    name: str
    args: tuple[object, ...] = ()


class Recorder:
    """Ordered call log, optionally shared across several fakes."""

    def __init__(self) -> None:
        self.entries: list[CallEntry] = []

    def record(self, name: str, *args: object) -> None:
        self.entries.append(CallEntry(name=name, args=args))

    @property
    def names(self) -> list[str]:
        return [entry.name for entry in self.entries]

    def clear(self) -> None:
        self.entries.clear()


@runtime_checkable
class Clock(Protocol):
    """Monotonic nanosecond clock port."""

    def now_ns(self) -> int:
        """Return monotonic nanoseconds from an arbitrary epoch."""
        ...


@runtime_checkable
class StopToken(Protocol):
    """Epoch-aware cooperative stop check."""

    def check(self, epoch: int) -> None:
        """Return normally when work for *epoch* may proceed, else raise."""
        ...


@runtime_checkable
class Planner(Protocol):
    """Planner port returning a validated proposal for the current context."""

    async def decide(self, context: object, deadline: int) -> Proposal:
        """Return one proposal before *deadline* (monotonic nanoseconds)."""
        ...


@runtime_checkable
class Driver(Protocol):
    """Driver port covering observation, local resolution, dispatch and read-back."""

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        """Observe the narrow surface in *scope* before *deadline*."""
        ...

    async def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        """Resolve one step locally without mutating driver state."""
        ...

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        """Dispatch one locally resolved intent with a one-shot permit."""
        ...

    async def read(self, check: Check, deadline: int) -> Verdict:
        """Read a trusted check independently before *deadline*."""
        ...

    async def close(self) -> None:
        """Release driver resources."""
        ...


@dataclass(frozen=True)
class RegisteredSpec:
    """Registered operation, skill or reader metadata."""

    id: str
    params: tuple[str, ...] = ()
    fields: tuple[str, ...] = ()


@runtime_checkable
class Registry(Protocol):
    """Read-only registry of operations, skills and trusted readers/fields."""

    def get_operation(self, operation_id: str) -> RegisteredSpec | None: ...

    def get_skill(self, skill_id: str) -> RegisteredSpec | None: ...

    def get_reader(self, reader_id: str) -> RegisteredSpec | None: ...

    def has_field(self, field_id: str) -> bool: ...


class _RecordedFake:
    def __init__(self, recorder: Recorder | None, prefix: str) -> None:
        self.recorder = recorder if recorder is not None else Recorder()
        self._prefix = prefix

    def _record(self, method: str, *args: object) -> None:
        self.recorder.record(f"{self._prefix}.{method}", *args)

    @property
    def calls(self) -> list[CallEntry]:
        return self.recorder.entries

    @property
    def call_names(self) -> list[str]:
        return self.recorder.names


def _require_non_negative_int(value: int, *, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _validate_identifier_list(values: Sequence[str], *, label: str) -> tuple[str, ...]:
    out = tuple(values)
    if any(not is_opaque_id(item) for item in out):
        raise ContractError(f"{label} must contain valid opaque identifiers")
    if len(set(out)) != len(out):
        raise ContractError(f"{label} must not contain duplicates")
    return out


class FakeRegistry(_RecordedFake):
    """In-memory registry with explicit registered parameters and fields."""

    def __init__(self, *, recorder: Recorder | None = None) -> None:
        super().__init__(recorder, "registry")
        self._operations: dict[str, RegisteredSpec] = {}
        self._skills: dict[str, RegisteredSpec] = {}
        self._readers: dict[str, RegisteredSpec] = {}
        self._fields: set[str] = set()

    def register_operation(self, operation_id: str, params: Sequence[str] = ()) -> None:
        if not is_opaque_id(operation_id):
            raise ContractError("operation id must be an opaque identifier")
        clean = _validate_identifier_list(params, label="operation parameters")
        self._operations[operation_id] = RegisteredSpec(id=operation_id, params=clean)
        self._record("register_operation", operation_id, clean)

    def register_skill(self, skill_id: str, params: Sequence[str] = ()) -> None:
        if not is_opaque_id(skill_id):
            raise ContractError("skill id must be an opaque identifier")
        clean = _validate_identifier_list(params, label="skill parameters")
        self._skills[skill_id] = RegisteredSpec(id=skill_id, params=clean)
        self._record("register_skill", skill_id, clean)

    def register_reader(self, reader_id: str, fields: Sequence[str] = ()) -> None:
        if not is_opaque_id(reader_id):
            raise ContractError("reader id must be an opaque identifier")
        clean = _validate_identifier_list(fields, label="reader fields")
        self._readers[reader_id] = RegisteredSpec(id=reader_id, fields=clean)
        self._fields.update(clean)
        self._record("register_reader", reader_id, clean)

    def register_field(self, field_id: str) -> None:
        if not is_opaque_id(field_id):
            raise ContractError("field id must be an opaque identifier")
        self._fields.add(field_id)
        self._record("register_field", field_id)

    def get_operation(self, operation_id: str) -> RegisteredSpec | None:
        self._record("get_operation", operation_id)
        return self._operations.get(operation_id)

    def get_skill(self, skill_id: str) -> RegisteredSpec | None:
        self._record("get_skill", skill_id)
        return self._skills.get(skill_id)

    def get_reader(self, reader_id: str) -> RegisteredSpec | None:
        self._record("get_reader", reader_id)
        return self._readers.get(reader_id)

    def has_field(self, field_id: str) -> bool:
        self._record("has_field", field_id)
        return field_id in self._fields


class FakeClock(_RecordedFake):
    """Deterministic monotonic clock for tests and fixtures."""

    def __init__(self, now_ns: int = 0, *, recorder: Recorder | None = None) -> None:
        super().__init__(recorder, "clock")
        self._now_ns = _require_non_negative_int(now_ns, label="now_ns")

    def now_ns(self) -> int:
        self._record("now_ns")
        return self._now_ns

    def advance(self, delta_ns: int) -> int:
        _require_non_negative_int(delta_ns, label="delta_ns")
        self._now_ns += delta_ns
        self._record("advance", delta_ns)
        return self._now_ns

    def set(self, now_ns: int) -> int:
        self._now_ns = _require_non_negative_int(now_ns, label="now_ns")
        self._record("set", now_ns)
        return self._now_ns


class FakeStopToken(_RecordedFake):
    """Deterministic stop token that records every epoch check."""

    def __init__(self, epoch: int = 0, *, recorder: Recorder | None = None) -> None:
        super().__init__(recorder, "stop")
        self._epoch = _require_non_negative_int(epoch, label="epoch")
        self._stopped = False

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def stopped(self) -> bool:
        return self._stopped

    def check(self, epoch: int) -> None:
        self._record("check", epoch)
        if self._stopped or epoch != self._epoch:
            raise StopRequested("stop token rejected this epoch")

    def trip(self) -> int:
        self._stopped = True
        self._epoch += 1
        self._record("trip")
        return self._epoch

    def resume(self, epoch: int | None = None) -> int:
        next_epoch = (
            self._epoch + 1 if epoch is None else _require_non_negative_int(epoch, label="epoch")
        )
        if next_epoch <= self._epoch:
            raise ValueError("resume epoch must advance")
        self._stopped = False
        self._epoch = next_epoch
        self._record("resume", next_epoch)
        return self._epoch


class FakePlanner(_RecordedFake):
    """Scripted planner that records context, deadline and ordered calls."""

    def __init__(
        self,
        proposals: Iterable[Proposal] = (),
        *,
        default: Proposal | None = None,
        recorder: Recorder | None = None,
    ) -> None:
        super().__init__(recorder, "planner")
        self._pending: deque[Proposal] = deque(proposals)
        self._default = default
        self.contexts: list[tuple[object, int]] = []

    def enqueue(self, proposal: Proposal) -> None:
        self._pending.append(proposal)

    async def decide(self, context: object, deadline: int) -> Proposal:
        _require_non_negative_int(deadline, label="deadline")
        self._record("decide", context, deadline)
        self.contexts.append((context, deadline))
        if self._pending:
            return self._pending.popleft()
        if self._default is not None:
            return self._default
        raise UnavailableError("no scripted proposal is available")


class FakeDriver(_RecordedFake):
    """In-memory driver recording ordered calls with no external I/O."""

    def __init__(
        self,
        observation: Observation | None = None,
        *,
        registry: Registry | None = None,
        clock: Clock | None = None,
        stop: StopToken | None = None,
        epoch: int = 0,
        results: Iterable[Result] = (),
        verdicts: Iterable[Verdict] = (),
        default_verdict: Verdict | None = None,
        effect_overrides: Mapping[StepOp, Effect] | None = None,
        before: Sequence[Check] = (),
        after: Sequence[Check] = (),
        frame: Frame | None = None,
        recorder: Recorder | None = None,
    ) -> None:
        super().__init__(recorder, "driver")
        self.epoch = _require_non_negative_int(epoch, label="epoch")
        self.observation = observation
        self.frame = frame
        self.registry = registry
        self.clock: Clock = clock if clock is not None else FakeClock(recorder=self.recorder)
        self.stop: StopToken = (
            stop if stop is not None else FakeStopToken(epoch=self.epoch, recorder=self.recorder)
        )
        self._results: deque[Result] = deque(results)
        self._verdicts: deque[Verdict] = deque(verdicts)
        self.default_verdict = default_verdict
        self.effect_overrides = dict(effect_overrides or {})
        self.before = tuple(before)
        self.after = tuple(after)
        self.closed = False

    def enqueue_result(self, result: Result) -> None:
        self._results.append(result)

    def enqueue_verdict(self, verdict: Verdict) -> None:
        self._verdicts.append(verdict)

    def _ensure_open(self, method: str) -> None:
        if self.closed:
            raise UnavailableError(f"driver is closed; cannot {method}")

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        self._record("observe", scope, deadline)
        self._ensure_open("observe")
        _require_non_negative_int(deadline, label="deadline")
        if self.observation is None:
            raise UnavailableError("no observation is configured")
        if self.observation.scope_id != scope.id:
            raise MismatchError("configured observation belongs to a different scope")
        if self.frame is not None and self.observation.frame_id != self.frame.id:
            raise MismatchError("configured frame does not match the observation frame_id")
        return self.observation

    async def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        self._record("resolve", step, obs, task)
        self._ensure_open("resolve")
        effect = self.effect_overrides.get(step.op, default_effect_for_op(step.op))
        deadline_ns = self.clock.now_ns() + task.deadline_ms * 1_000_000
        return resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=self.epoch,
            action_id=new_uuid4(),
            deadline_ns=deadline_ns,
            effect=effect,
            before=self.before,
            after=self.after,
            frame=self.frame,
        )

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        self._record("dispatch", intent, permit)
        self._ensure_open("dispatch")
        if self._results:
            return self._results.popleft()
        effect = ResultEffect.NONE if intent.effect == Effect.READ else ResultEffect.CONFIRMED
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=effect,
            evidence_ref=None,
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        self._record("read", check, deadline)
        self._ensure_open("read")
        _require_non_negative_int(deadline, label="deadline")
        if self.registry is not None:
            spec = self.registry.get_reader(check.reader)
            if spec is None:
                raise ContractError("check reader is not registered")
            if check.field not in spec.fields and not self.registry.has_field(check.field):
                raise ContractError("check field is not registered for this reader")
        if self._verdicts:
            return self._verdicts.popleft()
        if self.default_verdict is not None:
            return self.default_verdict
        raise UnavailableError("no scripted verdict is available")

    async def close(self) -> None:
        self._record("close")
        self.closed = True
