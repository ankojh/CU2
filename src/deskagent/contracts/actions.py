"""Action protocol: proposal schema, local intent resolution and results.

A proposal is untrusted planner output. It carries no authority fields:
run identity, action identity, epoch, scope, revision, checks, effect and
deadline are computed locally by :func:`resolve_intent` and represented by
:class:`Intent`. Resolution and validation are pure functions.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal, Self

from pydantic import Field, field_validator, model_validator

from .errors import (
    ContractError,
    ErrorCode,
    InvalidProposalError,
    MismatchError,
    StaleObservationError,
    TaskNotVerifiableError,
)
from .types import (
    MAX_ARGS,
    MAX_STEPS,
    PROTOCOL_VERSION,
    Check,
    Frame,
    JsonScalar,
    Lane,
    NonNegInt,
    Observation,
    OpaqueId,
    ResourceRef,
    Slot,
    SlotKind,
    Task,
    Uuid4Str,
    WireModel,
    parse_wire,
    task_allows_writes,
)

if TYPE_CHECKING:
    from .ports import Registry

__all__ = [
    "ACT_OPS",
    "Effect",
    "Intent",
    "Mode",
    "Proposal",
    "Result",
    "ResultEffect",
    "ResultStatus",
    "Step",
    "StepArg",
    "StepOp",
    "default_effect_for_op",
    "parse_intent",
    "parse_proposal",
    "parse_result",
    "resolve_intent",
    "validate_proposal_for",
    "validate_step_context",
]


class Mode(StrEnum):
    ACT = "act"
    OBSERVE = "observe"
    SKILL = "skill"
    CLARIFY = "clarify"
    FINISH = "finish"


class StepOp(StrEnum):
    CLICK = "click"
    FILL = "fill"
    PRESS = "press"
    SCROLL = "scroll"
    POINT = "point"
    INVOKE = "invoke"
    INSPECT = "inspect"
    RUN_SKILL = "run_skill"


ACT_OPS: frozenset[StepOp] = frozenset(
    {
        StepOp.CLICK,
        StepOp.FILL,
        StepOp.PRESS,
        StepOp.SCROLL,
        StepOp.POINT,
        StepOp.INVOKE,
    }
)
STEP_OPS: frozenset[StepOp] = ACT_OPS | {StepOp.INSPECT, StepOp.RUN_SKILL}
PRESS_KEYS: frozenset[str] = frozenset({"Tab", "Escape", "Enter"})


class Effect(StrEnum):
    READ = "read"
    DRAFT = "draft"
    COMMIT = "commit"
    DENY = "deny"


class ResultStatus(StrEnum):
    OK = "ok"
    REFUSED = "refused"
    UNKNOWN = "unknown"


class ResultEffect(StrEnum):
    NONE = "none"
    POSSIBLE = "possible"
    CONFIRMED = "confirmed"


class StepArg(WireModel):
    """One named binding from a step argument to an authorized task slot."""

    name: OpaqueId
    slot: OpaqueId


class Step(WireModel):
    """One proposed action step. Coordinates are only valid for ``point``."""

    op: StepOp
    target: OpaqueId
    args: list[StepArg]
    x: NonNegInt | None
    y: NonNegInt | None

    @model_validator(mode="after")
    def _check_step_shape(self) -> Self:
        if len(self.args) > MAX_ARGS:
            raise ValueError(f"a step may bind at most {MAX_ARGS} arguments")
        names = [arg.name for arg in self.args]
        if len(set(names)) != len(names):
            raise ValueError("duplicate argument bindings are not allowed")

        if self.op in (StepOp.CLICK, StepOp.INSPECT):
            if self.args:
                raise ValueError(f"{self.op.value} takes no arguments")
            if self.x is not None or self.y is not None:
                raise ValueError(f"{self.op.value} must have x and y null")
        elif self.op == StepOp.POINT:
            if self.args:
                raise ValueError("point takes no arguments")
            if self.x is None or self.y is None:
                raise ValueError("point requires integer x and y coordinates")
            if type(self.x) is not int or type(self.y) is not int:
                raise ValueError("point coordinates must be integers, not booleans")
        elif self.op == StepOp.FILL:
            if names != ["value"]:
                raise ValueError("fill requires exactly one binding named 'value'")
            if self.x is not None or self.y is not None:
                raise ValueError("fill must have x and y null")
        elif self.op == StepOp.PRESS:
            if names != ["key"]:
                raise ValueError("press requires exactly one binding named 'key'")
            if self.x is not None or self.y is not None:
                raise ValueError("press must have x and y null")
        elif self.op == StepOp.SCROLL:
            if names != ["delta"]:
                raise ValueError("scroll requires exactly one binding named 'delta'")
            if self.x is not None or self.y is not None:
                raise ValueError("scroll must have x and y null")
        elif self.op in (StepOp.INVOKE, StepOp.RUN_SKILL) and (
            self.x is not None or self.y is not None
        ):
            raise ValueError(f"{self.op.value} must have x and y null")
        return self


class Proposal(WireModel):
    """The single ``propose`` tool response returned by a planner."""

    v: Literal[1]
    observation: OpaqueId
    mode: Mode
    message: str | None
    steps: list[Step]

    @field_validator("v", mode="before")
    @classmethod
    def _check_version(cls, value: Any) -> int:
        if type(value) is not int or value != PROTOCOL_VERSION:
            raise ValueError("version must be integer 1")
        return value

    @model_validator(mode="after")
    def _check_mode_contract(self) -> Self:
        mode = self.mode
        if mode == Mode.ACT:
            if not (1 <= len(self.steps) <= MAX_STEPS):
                raise ValueError(f"act mode requires 1 to {MAX_STEPS} steps")
            if any(step.op not in ACT_OPS for step in self.steps):
                raise ValueError("act mode only permits act step operations")
            if self.message is not None:
                raise ValueError("act message must be null")
        elif mode == Mode.OBSERVE:
            if len(self.steps) != 1 or self.steps[0].op != StepOp.INSPECT:
                raise ValueError("observe mode requires exactly one inspect step")
            if self.message is not None:
                raise ValueError("observe message must be null")
        elif mode == Mode.SKILL:
            if len(self.steps) != 1 or self.steps[0].op != StepOp.RUN_SKILL:
                raise ValueError("skill mode requires exactly one run_skill step")
            if self.message is not None:
                raise ValueError("skill message must be null")
        elif mode == Mode.CLARIFY:
            if self.steps:
                raise ValueError("clarify mode requires zero steps")
            if self.message is None or not self.message.strip():
                raise ValueError("clarify mode requires a non-empty question")
        elif mode == Mode.FINISH and self.steps:
            raise ValueError("finish mode requires zero steps")
        return self

    @property
    def tool_name(self) -> str:
        return "propose"


class Intent(WireModel):
    """Locally resolved action authority and bindings for one step."""

    run_id: Uuid4Str
    action_id: Uuid4Str
    epoch: NonNegInt
    lane: Lane
    op: StepOp
    target: OpaqueId
    bindings: dict[OpaqueId, JsonScalar] = Field(
        json_schema_extra={"additionalProperties": False},
    )
    scope_id: Uuid4Str
    revision: NonNegInt
    before: list[Check]
    after: list[Check]
    effect: Effect
    deadline_ns: NonNegInt


class Result(WireModel):
    """Driver outcome for one dispatched intent."""

    action_id: Uuid4Str
    status: ResultStatus
    code: ErrorCode
    effect: ResultEffect
    evidence_ref: ResourceRef | None


def default_effect_for_op(op: StepOp) -> Effect:
    """Conservative default effect before policy classification overrides it."""
    if op == StepOp.INSPECT:
        return Effect.READ
    if op == StepOp.FILL:
        return Effect.DRAFT
    return Effect.COMMIT


def _slot_for(task: Task, slot_name: str) -> Slot:
    slot = task.slots.get(slot_name)
    if slot is None:
        raise ContractError("argument references a slot that is not authorized by the task")
    return slot


def _validate_registration(step: Step, registry: Registry | None) -> None:
    if step.op == StepOp.INVOKE:
        if registry is None:
            raise ContractError("registered operation lookup requires a registry")
        spec = registry.get_operation(step.target)
        if spec is None:
            raise ContractError("invoke target is not a registered operation")
        expected = tuple(spec.params)
    elif step.op == StepOp.RUN_SKILL:
        if registry is None:
            raise ContractError("registered skill lookup requires a registry")
        spec = registry.get_skill(step.target)
        if spec is None:
            raise ContractError("run_skill target is not a registered skill")
        expected = tuple(spec.params)
    else:
        return
    actual = tuple(arg.name for arg in step.args)
    if len(actual) != len(expected) or set(actual) != set(expected):
        raise ContractError("arguments must bind exactly the registered parameters")


def _bindings_for(step: Step, task: Task) -> dict[str, JsonScalar]:
    bindings: dict[str, JsonScalar] = {}
    for arg in step.args:
        slot = _slot_for(task, arg.slot)
        if step.op == StepOp.FILL:
            if slot.kind != SlotKind.TEXT or type(slot.value) is not str:
                raise ContractError("fill value must resolve to a text slot")
        elif step.op == StepOp.PRESS:
            if (
                slot.kind != SlotKind.TEXT
                or type(slot.value) is not str
                or slot.value not in PRESS_KEYS
            ):
                raise ContractError("press key must resolve to Tab, Escape or Enter")
        elif step.op == StepOp.SCROLL and (
            slot.kind != SlotKind.INT
            or type(slot.value) is not int
            or slot.value == 0
            or not (-5 <= slot.value <= 5)
        ):
            raise ContractError("scroll delta must resolve to signed lines -5..-1 or 1..5")
        bindings[arg.name] = slot.value
    return bindings


def validate_step_context(
    step: Step,
    observation: Observation,
    task: Task,
    registry: Registry | None = None,
    frame: Frame | None = None,
) -> None:
    """Validate a step's target, slot bindings, registration and frame bounds."""
    if observation.scope_id != task.scope_id:
        raise MismatchError("observation and task scopes differ")

    issued = {observation.surface} | {node.ref for node in observation.nodes}
    if observation.frame_id is not None:
        issued.add(observation.frame_id)

    if step.op in (
        StepOp.CLICK,
        StepOp.FILL,
        StepOp.PRESS,
        StepOp.SCROLL,
        StepOp.POINT,
        StepOp.INSPECT,
    ):
        if step.target not in issued:
            raise ContractError("target is not an issued node, frame or surface")
    elif step.op in (StepOp.INVOKE, StepOp.RUN_SKILL):
        _validate_registration(step, registry)
    else:  # pragma: no cover - StepOp is closed; kept as fail-closed guard
        raise ContractError("unsupported step operation")

    if step.op == StepOp.POINT:
        if observation.frame_id is None:
            raise ContractError("point requires an observation with an issued frame")
        if frame is None:
            raise ContractError("point requires Frame metadata for the issued frame")
        if step.target != observation.frame_id:
            raise MismatchError("point target must be the issued frame")
        if frame.id != observation.frame_id:
            raise MismatchError("frame metadata does not match the observation frame_id")
        if step.x is None or step.y is None:
            raise ContractError("point requires integer x and y coordinates")
        if not (0 <= step.x < frame.encoded_width and 0 <= step.y < frame.encoded_height):
            raise ContractError("point coordinates are outside the issued frame pixel grid")

    _bindings_for(step, task)


def resolve_intent(
    step: Step,
    obs: Observation,
    task: Task,
    *,
    registry: Registry | None,
    epoch: int,
    action_id: str,
    deadline_ns: int,
    effect: Effect | None = None,
    before: Sequence[Check] = (),
    after: Sequence[Check] = (),
    frame: Frame | None = None,
) -> Intent:
    """Pure local resolution of one step into an Intent with authority fields."""
    if not task_allows_writes(task) and step.op != StepOp.INSPECT:
        raise TaskNotVerifiableError(
            "a task without trusted checks permits observation and clarification only"
        )
    validate_step_context(step, obs, task, registry, frame)
    bindings = _bindings_for(step, task)
    return Intent(
        run_id=obs.run_id,
        action_id=action_id,
        epoch=epoch,
        lane=obs.lane,
        op=step.op,
        target=step.target,
        bindings=bindings,
        scope_id=task.scope_id,
        revision=obs.revision,
        before=list(before),
        after=list(after),
        effect=effect if effect is not None else default_effect_for_op(step.op),
        deadline_ns=deadline_ns,
    )


def validate_proposal_for(
    proposal: Proposal,
    *,
    observation: Observation,
    task: Task,
    registry: Registry | None = None,
    frame: Frame | None = None,
) -> None:
    """Validate a proposal against the current observation, task and registry."""
    if proposal.observation != observation.id:
        raise StaleObservationError("proposal observation does not equal the current handle")
    if observation.scope_id != task.scope_id:
        raise MismatchError("observation and task scopes differ")
    if not task_allows_writes(task) and proposal.mode not in (Mode.OBSERVE, Mode.CLARIFY):
        raise TaskNotVerifiableError(
            "a task without trusted checks permits observation and clarification only"
        )
    for step in proposal.steps:
        validate_step_context(step, observation, task, registry, frame)


def parse_proposal(payload: str | bytes | bytearray) -> Proposal:
    """Parse strict JSON into a Proposal, raising contract-specific errors."""
    return parse_wire(Proposal, payload, error_cls=InvalidProposalError)


def parse_intent(payload: str | bytes | bytearray) -> Intent:
    return parse_wire(Intent, payload)


def parse_result(payload: str | bytes | bytearray) -> Result:
    return parse_wire(Result, payload)
