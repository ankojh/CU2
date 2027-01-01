"""Compile reviewed skills into straight-line templates and execute them safely.

``compile(bundle, task)`` validates the whole skill/task pairing up front and
yields one :class:`Template` per operation.  The executor re-observes and
re-resolves every step against live issued refs, rechecks the active digest,
scope, grant, rules and deadline, uses ticket 03 classification/one-shot
permits, preserves ticket 04 receipts and quarantines a version on unexpected
postconditions.  Final templates always retain every original task check.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar, cast

from ..contracts.actions import (
    Effect,
    Intent,
    Result,
    ResultStatus,
    Step,
    StepArg,
    StepOp,
    default_effect_for_op,
    resolve_intent,
)
from ..contracts.errors import (
    DeskAgentError,
    StopRequested,
    TaskNotVerifiableError,
)
from ..contracts.ports import Clock, Driver, RegisteredSpec, Registry
from ..contracts.types import (
    Check,
    CheckOp,
    JsonScalar,
    Lane,
    Node,
    Observation,
    Scope,
    SlotKind,
    SlotOrigin,
    Task,
    Verdict,
    VerdictState,
    is_opaque_id,
    is_resource_ref,
    strict_json_loads,
)
from ..resources import resource_path
from ..safety import (
    Approval,
    ApprovalError,
    DispatchGate,
    OperationSpec,
    PermitAuthority,
    PermitError,
    PolicyDenied,
    PolicyProfile,
    SafetyError,
    StopController,
    Surface,
    TargetSpec,
    WatchdogHealth,
    authorize,
    classify,
    load_profile,
)
from ..state.db import JournalError
from ..state.receipts import ActionState, Journal
from .match import (
    _DESTINATION_ARG_NAMES,
    ExplicitSkillCommand,
    Grant,
    KnowledgeMatcher,
    KnowledgeMatchError,
    MatchContext,
    ScreenMatch,
    match_anchor,
    match_screen,
    observation_evidence_facts,
    rule_trusted_facts,
)
from .registry import (
    BundleStatus,
    KnowledgeRegistry,
    LoadedBundle,
    RuntimeGuard,
    scope_hash,
)
from .schema import Anchor, DestinationPredicate, MapDocument, NamedCheck, Screen
from .validate import (
    MAX_STEP_TIMEOUT_MS,
    KnowledgeDisabledError,
    KnowledgeError,
    KnowledgeIntegrityError,
    KnowledgeQuarantinedError,
    KnowledgeScopeError,
    KnowledgeValidationError,
    evaluate_rules,
    parse_datetime_utc,
    rules_expired,
    validate_bundle,
)

__all__ = [
    "DRIFT_REASONS",
    "MAX_REMAINING_GOAL_BYTES",
    "MAX_REMAINING_GOAL_POST_CHECKS",
    "MAX_REMAINING_GOAL_STEPS",
    "REMAINING_GOAL_STEP_OPS",
    "MatchSnapshot",
    "ReconcileConfirmation",
    "ReconciliationConfirmation",
    "ReconciliationResult",
    "RemainingGoal",
    "RemainingGoalError",
    "RemainingStep",
    "RunStatus",
    "SkillDiagnostic",
    "SkillExecutor",
    "SkillRunResult",
    "SkillRuntimeContext",
    "StepReceipt",
    "Template",
    "TemplateTransition",
    "VerifiedStepRef",
    "compile",
    "compile_templates",
    "parse_remaining_goal",
    "run_skill",
]

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_BODY_BYTES = 4096
_UI_OPS = frozenset({StepOp.CLICK, StepOp.FILL, StepOp.PRESS, StepOp.SCROLL, StepOp.INSPECT})

DRIFT_REASONS: frozenset[str] = frozenset(
    {
        "missing_anchor",
        "duplicate_anchor",
        "disabled_anchor",
        "hidden_anchor",
        "ancestor_mismatch",
        "entry_mismatch",
        "entry_not_matched",
        "anchor_set_mismatch",
    }
)
REMAINING_GOAL_STEP_OPS: frozenset[str] = frozenset(
    {"click", "fill", "press", "scroll", "invoke", "inspect"}
)
MAX_REMAINING_GOAL_STEPS = 12
MAX_REMAINING_GOAL_POST_CHECKS = 16
MAX_REMAINING_GOAL_BYTES = 4096
_REMAINING_GOAL_KEYS: frozenset[str] = frozenset(
    {
        "v",
        "skill_name",
        "version",
        "digest",
        "scope_hash",
        "next_step_index",
        "reason",
        "verified_steps",
        "remaining_steps",
        "post_checks",
    }
)
_VERIFIED_STEP_KEYS: frozenset[str] = frozenset({"step_index", "check_id"})
_REMAINING_STEP_KEYS: frozenset[str] = frozenset({"step_index", "op", "anchor_id", "check_id"})


@dataclass(frozen=True)
class TemplateTransition:
    from_screen: str
    to_screen: str
    via: str
    destination_name: str | None
    predicate: DestinationPredicate | None


@dataclass(frozen=True)
class Template:
    """One compiled operation plus locally assigned pre/postconditions."""

    bundle_digest: str
    bundle_scope_hash: str
    app: str
    skill_name: str
    skill_version: int
    step_index: int
    step_count: int
    op: StepOp
    anchor: Anchor
    args: tuple[StepArg, ...]
    check_name: str
    check: NamedCheck
    final_post_checks: tuple[tuple[str, NamedCheck], ...]
    before_checks: tuple[Check, ...]
    after_checks: tuple[Check, ...]
    timeout_ms: int
    transition: TemplateTransition | None
    is_final: bool
    final_task_checks: tuple[Check, ...]

    @property
    def capability(self) -> str:
        if self.anchor.operation is not None:
            return self.anchor.operation
        return self.skill_name

    @property
    def bind_map(self) -> dict[str, str]:
        return {arg.name: arg.slot for arg in self.args}

    def to_step(self, screen: ScreenMatch) -> Step:
        if self.anchor.operation is not None:
            if self.op != StepOp.INVOKE:
                raise KnowledgeValidationError("operation anchor requires invoke")
            target = self.anchor.operation
        else:
            binding = screen.anchors.get(self.anchor.id)
            if binding is None or binding.node is None:
                raise KnowledgeMatchError(
                    f"anchor {self.anchor.id!r} is not resolved on the current screen",
                    reason="missing_anchor",
                )
            target = binding.node.ref
        return Step(
            op=self.op,
            target=target,
            args=list(self.args),
            x=None,
            y=None,
        )


class _MapContractRegistry:
    """Registry view for contract resolution when caller supplies none."""

    def __init__(self, map_doc: MapDocument) -> None:
        self._operations: dict[str, RegisteredSpec] = {}
        self._readers: dict[str, RegisteredSpec] = {}
        self._fields: set[str] = set()
        for screen in map_doc.screens:
            for anchor in screen.anchors:
                if anchor.operation is not None and anchor.params is not None:
                    self._operations[anchor.operation] = RegisteredSpec(
                        id=anchor.operation, params=tuple(anchor.params)
                    )
        for check in map_doc.checks.values():
            if check.kind == "reader" and check.reader is not None and check.field is not None:
                existing = self._readers.get(check.reader)
                fields = list(existing.fields) if existing is not None else []
                if check.field not in fields:
                    fields.append(check.field)
                self._readers[check.reader] = RegisteredSpec(id=check.reader, fields=tuple(fields))
                self._fields.add(check.field)

    def get_operation(self, operation_id: str) -> RegisteredSpec | None:
        return self._operations.get(operation_id)

    def get_skill(self, skill_id: str) -> RegisteredSpec | None:
        del skill_id
        return None

    def get_reader(self, reader_id: str) -> RegisteredSpec | None:
        return self._readers.get(reader_id)

    def has_field(self, field_id: str) -> bool:
        return field_id in self._fields


def _contract_check_for_named(check: NamedCheck, *, name: str, task: Task) -> Check | None:
    if check.kind != "reader":
        return None
    assert (
        check.reader is not None
        and check.subject is not None
        and check.field is not None
        and check.op is not None
    )
    if check.slot is not None:
        slot = task.slots.get(check.slot)
        if slot is None:
            raise KnowledgeValidationError(
                f"named check {name!r} references an unauthorized task slot"
            )
    return Check(
        reader=check.reader,
        subject=check.subject,
        field=check.field,
        op=check.op,
        expected_slot=check.slot,
    )


def _validate_workspace_create_draft(bind: Mapping[str, str], task: Task, anchor: Anchor) -> None:
    params = list(anchor.params or ())
    if set(params) != {"dest", "body"}:
        raise KnowledgeValidationError(
            "workspace.create_draft must bind exactly dest and body parameters"
        )
    dest_name = bind.get("dest")
    body_name = bind.get("body")
    dest_slot = task.slots.get(dest_name or "")
    body_slot = task.slots.get(body_name or "")
    if dest_slot is None or body_slot is None:
        raise KnowledgeValidationError("workspace.create_draft requires dest and body slots")
    if dest_slot.kind not in (SlotKind.TEXT, SlotKind.RESOURCE):
        raise KnowledgeValidationError("workspace.create_draft dest must be text or resource")
    if dest_slot.origin != SlotOrigin.USER:
        raise KnowledgeValidationError(
            "workspace.create_draft destination must be an authorized user slot"
        )
    dest_value = dest_slot.value
    if not isinstance(dest_value, str) or not dest_value:
        raise KnowledgeValidationError("workspace.create_draft dest must be a non-empty path")
    if (
        dest_value.startswith(("/", "~", "\\"))
        or ".." in Path(dest_value).parts
        or "\x00" in dest_value
        or "\\" in dest_value
        or any(ord(char) < 32 for char in dest_value)
    ):
        raise KnowledgeValidationError(
            "workspace.create_draft destination must be a relative scoped path"
        )
    if body_slot.kind != SlotKind.TEXT:
        raise KnowledgeValidationError("workspace.create_draft body must be text")
    if body_slot.origin == SlotOrigin.UNTRUSTED:
        raise KnowledgeValidationError(
            "workspace.create_draft body cannot come from untrusted content"
        )
    body_value = body_slot.value
    if not isinstance(body_value, str):
        raise KnowledgeValidationError("workspace.create_draft body must be text")
    if len(body_value.encode("utf-8")) > _MAX_BODY_BYTES:
        raise KnowledgeValidationError("workspace.create_draft body exceeds 4096 bytes")


def compile_templates(
    bundle: LoadedBundle,
    task: Task,
    *,
    contract_registry: Registry | None = None,
) -> tuple[Template, ...]:
    """Validate and compile a bundle into immutable one-operation templates."""
    if not isinstance(bundle, LoadedBundle):
        raise KnowledgeValidationError("compile requires an integrity-checked LoadedBundle")
    if not isinstance(task, Task):
        raise KnowledgeValidationError("compile requires a validated Task")
    if task.profile.strip() == "":
        raise KnowledgeValidationError("task profile must be non-empty")
    validate_bundle(
        bundle.map,
        bundle.rules,
        bundle.skill,
        app=bundle.app,
        name=bundle.name,
        version=bundle.version,
        scope_hash=bundle.scope_hash,
        registry=contract_registry,
        reject_expired=False,
    )
    if not task.checks:
        raise TaskNotVerifiableError(
            "a task without trusted checks cannot execute a write-capable skill"
        )
    skill = bundle.skill
    map_doc = bundle.map
    for input_name, input_kind in skill.inputs.items():
        slot = task.slots.get(input_name)
        if slot is None:
            raise KnowledgeValidationError("task is missing a required skill input slot")
        if slot.kind.value != input_kind or slot.kind == SlotKind.SECRET_REF:
            raise KnowledgeValidationError("task slot type does not match the skill input type")
    anchors: dict[str, tuple[Anchor, Any]] = {}
    screens_by_id = {screen.id: screen for screen in map_doc.screens}
    for screen in map_doc.screens:
        for anchor in screen.anchors:
            anchors[anchor.id] = (anchor, screen)
    if skill.entry not in screens_by_id:
        raise KnowledgeValidationError("skill entry screen is not defined in the map")
    current_screen = screens_by_id[skill.entry]
    if not current_screen.entry:
        raise KnowledgeValidationError("skill entry is not the map entry screen")
    templates: list[Template] = []
    step_count = len(skill.steps)
    for index, step in enumerate(skill.steps):
        found = anchors.get(step.anchor)
        if found is None:
            raise KnowledgeValidationError("skill step references an unknown anchor")
        anchor, owner_screen = found
        if owner_screen.id != current_screen.id:
            raise KnowledgeValidationError(
                "skill steps must follow the map's declared screen sequence"
            )
        op = StepOp(step.op)
        if step.op in ("click", "fill", "press", "scroll", "inspect"):
            if anchor.operation is not None:
                raise KnowledgeValidationError("UI step cannot target an operation anchor")
        elif anchor.operation is None or anchor.params is None:
            raise KnowledgeValidationError("invoke step requires an operation anchor")
        if step.op == "invoke":
            for arg_name, slot_name in step.bind.items():
                if arg_name.lower() in _DESTINATION_ARG_NAMES:
                    slot = task.slots.get(slot_name)
                    if slot is None or slot.origin != SlotOrigin.USER:
                        raise KnowledgeValidationError(
                            "invoke destination arguments require authorized user slots"
                        )
        if step.op == "invoke" and anchor.operation == "workspace.create_draft":
            _validate_workspace_create_draft(step.bind, task, anchor)
        check = map_doc.checks[step.check]
        after_checks: list[Check] = []
        step_contract_check = _contract_check_for_named(check, name=step.check, task=task)
        if step_contract_check is not None:
            after_checks.append(step_contract_check)
        transition_def = next(
            (item for item in current_screen.allowed_transitions if item.via == anchor.id),
            None,
        )
        transition: TemplateTransition | None = None
        next_screen: Screen = current_screen
        if transition_def is not None:
            candidate_screen = screens_by_id.get(transition_def.to)
            if candidate_screen is None:
                raise KnowledgeValidationError("transition target screen is undefined")
            next_screen = candidate_screen
            destination_name = transition_def.destination
            predicate = (
                current_screen.destinations.get(destination_name)
                if destination_name is not None
                else None
            )
            if destination_name is not None and predicate is None:
                raise KnowledgeValidationError("transition destination predicate is undefined")
            transition = TemplateTransition(
                from_screen=current_screen.id,
                to_screen=next_screen.id,
                via=anchor.id,
                destination_name=destination_name,
                predicate=predicate,
            )
        is_final = index == step_count - 1
        final_post_checks: list[tuple[str, NamedCheck]] = []
        final_task_checks: tuple[Check, ...] = ()
        if is_final:
            for post_name in skill.post:
                post_check = map_doc.checks[post_name]
                final_post_checks.append((post_name, post_check))
                post_contract = _contract_check_for_named(post_check, name=post_name, task=task)
                if post_contract is not None:
                    after_checks.append(post_contract)
            # Preserve every original task check verbatim; skill checks can
            # only add to, never replace or weaken, the trusted final checks.
            final_task_checks = tuple(task.checks)
            after_checks.extend(task.checks)
        timeout_ms = min(MAX_STEP_TIMEOUT_MS, max(1, task.deadline_ms))
        templates.append(
            Template(
                bundle_digest=bundle.digest,
                bundle_scope_hash=bundle.scope_hash,
                app=bundle.app,
                skill_name=bundle.name,
                skill_version=bundle.version,
                step_index=index,
                step_count=step_count,
                op=op,
                anchor=anchor,
                args=tuple(
                    StepArg(name=name, slot=slot) for name, slot in sorted(step.bind.items())
                ),
                check_name=step.check,
                check=check,
                final_post_checks=tuple(final_post_checks),
                before_checks=(),
                after_checks=tuple(after_checks),
                timeout_ms=timeout_ms,
                transition=transition,
                is_final=is_final,
                final_task_checks=final_task_checks,
            )
        )
        current_screen = next_screen
    return tuple(templates)


def compile(
    bundle: LoadedBundle,
    task: Task,
    *,
    contract_registry: Registry | None = None,
) -> Iterator[Template]:
    """Return an iterator over validated one-operation templates."""
    return iter(compile_templates(bundle, task, contract_registry=contract_registry))


# ---------------------------------------------------------------------------
# Runtime execution
# ---------------------------------------------------------------------------


class RunStatus(StrEnum):
    VERIFIED = "verified"
    REFUSED = "refused"
    BLOCKED = "blocked"
    DISABLED = "disabled"
    QUARANTINED = "quarantined"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True)
class SkillDiagnostic:
    """Safe diagnostic with affected capability and never raw data."""

    code: str
    capability: str
    reason: str
    digest: str | None = None
    step_index: int | None = None


@dataclass(frozen=True)
class StepReceipt:
    action_id: str
    step_index: int
    intent_digest: str | None
    state: str
    result_status: str | None
    result_code: str | None
    effect: str
    evidence_ref: str | None
    journal_receipt_id: str | None


class RemainingGoalError(KnowledgeValidationError):
    """Strict validation error for a serialized RemainingGoal payload."""

    def __init__(self, message: str, *, error_code: str) -> None:
        super().__init__(message)
        self.error_code = error_code


def _require_rg_int(
    value: Any, *, label: str, minimum: int, maximum: int, error_code: str = "invalid_type"
) -> int:
    if type(value) is not int:
        raise RemainingGoalError(f"{label} must be an integer", error_code="invalid_type")
    if value < minimum or value > maximum:
        raise RemainingGoalError(f"{label} is out of range", error_code=error_code)
    return value


def _require_rg_id(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise RemainingGoalError(f"{label} must be a string", error_code="invalid_type")
    if not is_opaque_id(value):
        raise RemainingGoalError(f"{label} must be a safe opaque id", error_code="invalid_id")
    return value


def _require_rg_hex64(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise RemainingGoalError(f"{label} must be a string", error_code="invalid_type")
    if _HEX64_RE.fullmatch(value) is None:
        raise RemainingGoalError(
            f"{label} must be 64 lowercase hex characters", error_code="invalid_digest"
        )
    return value


@dataclass(frozen=True)
class VerifiedStepRef:
    """Index and check id of one already-verified step in a reviewed skill."""

    step_index: int
    check_id: str

    def __post_init__(self) -> None:
        _require_rg_int(
            self.step_index,
            label="verified_step.step_index",
            minimum=0,
            maximum=MAX_REMAINING_GOAL_STEPS - 1,
            error_code="invalid_steps",
        )
        _require_rg_id(self.check_id, label="verified_step.check_id")

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "check_id": self.check_id,
        }


@dataclass(frozen=True)
class RemainingStep:
    """One unfinished reviewed skill step (ids only, never slot values or labels)."""

    step_index: int
    op: str
    anchor_id: str
    check_id: str

    def __post_init__(self) -> None:
        _require_rg_int(
            self.step_index,
            label="remaining_step.step_index",
            minimum=0,
            maximum=MAX_REMAINING_GOAL_STEPS - 1,
            error_code="invalid_steps",
        )
        if not isinstance(self.op, str):
            raise RemainingGoalError(
                "remaining_step.op must be a string", error_code="invalid_type"
            )
        if self.op not in REMAINING_GOAL_STEP_OPS:
            raise RemainingGoalError("remaining_step.op is not allowed", error_code="invalid_op")
        _require_rg_id(self.anchor_id, label="remaining_step.anchor_id")
        _require_rg_id(self.check_id, label="remaining_step.check_id")

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "op": self.op,
            "anchor_id": self.anchor_id,
            "check_id": self.check_id,
        }


@dataclass(frozen=True)
class RemainingGoal:
    """Sanitized continuation descriptor emitted only on clean pre-dispatch UI drift."""

    v: int
    skill_name: str
    version: int
    digest: str
    scope_hash: str
    next_step_index: int
    reason: str
    verified_steps: tuple[VerifiedStepRef, ...]
    remaining_steps: tuple[RemainingStep, ...]
    post_checks: tuple[str, ...]

    def __post_init__(self) -> None:
        if type(self.v) is not int:
            raise RemainingGoalError("v must be an integer", error_code="invalid_type")
        if self.v != 1:
            raise RemainingGoalError(
                "unsupported RemainingGoal version", error_code="unknown_version"
            )
        _require_rg_id(self.skill_name, label="skill_name")
        _require_rg_int(
            self.version, label="version", minimum=1, maximum=1_000_000, error_code="invalid_steps"
        )
        _require_rg_hex64(self.digest, label="digest")
        _require_rg_hex64(self.scope_hash, label="scope_hash")
        _require_rg_int(
            self.next_step_index,
            label="next_step_index",
            minimum=0,
            maximum=MAX_REMAINING_GOAL_STEPS - 1,
            error_code="invalid_steps",
        )
        if not isinstance(self.reason, str):
            raise RemainingGoalError("reason must be a string", error_code="invalid_type")
        if self.reason not in DRIFT_REASONS:
            raise RemainingGoalError(
                "reason is not an allowlisted drift code", error_code="invalid_reason"
            )
        if not isinstance(self.verified_steps, tuple) or not all(
            isinstance(item, VerifiedStepRef) for item in self.verified_steps
        ):
            raise RemainingGoalError(
                "verified_steps must be VerifiedStepRef items", error_code="invalid_type"
            )
        if not isinstance(self.remaining_steps, tuple) or not all(
            isinstance(item, RemainingStep) for item in self.remaining_steps
        ):
            raise RemainingGoalError(
                "remaining_steps must be RemainingStep items", error_code="invalid_type"
            )
        if not isinstance(self.post_checks, tuple):
            raise RemainingGoalError(
                "post_checks must be a tuple of check ids", error_code="invalid_type"
            )
        if len(self.verified_steps) > MAX_REMAINING_GOAL_STEPS:
            raise RemainingGoalError("too many verified_steps", error_code="too_many_items")
        if len(self.remaining_steps) > MAX_REMAINING_GOAL_STEPS:
            raise RemainingGoalError("too many remaining_steps", error_code="too_many_items")
        if len(self.post_checks) > MAX_REMAINING_GOAL_POST_CHECKS:
            raise RemainingGoalError("too many post_checks", error_code="too_many_items")
        if len(self.verified_steps) != self.next_step_index:
            raise RemainingGoalError(
                "verified_steps length must match next_step_index", error_code="invalid_steps"
            )
        for index, verified in enumerate(self.verified_steps):
            if verified.step_index != index:
                raise RemainingGoalError(
                    "verified_steps indices must be contiguous from 0", error_code="invalid_steps"
                )
        if not self.remaining_steps:
            raise RemainingGoalError(
                "remaining_steps must be non-empty", error_code="invalid_steps"
            )
        if len(self.verified_steps) + len(self.remaining_steps) > MAX_REMAINING_GOAL_STEPS:
            raise RemainingGoalError(
                "total steps exceed maximum allowed", error_code="too_many_items"
            )
        for offset, remaining in enumerate(self.remaining_steps):
            if remaining.step_index != self.next_step_index + offset:
                raise RemainingGoalError(
                    "remaining_steps indices must be contiguous from next_step_index",
                    error_code="invalid_steps",
                )
        seen_post: set[str] = set()
        for check_id in self.post_checks:
            _require_rg_id(check_id, label="post_checks[]")
            if check_id in seen_post:
                raise RemainingGoalError("post_checks must be unique", error_code="invalid_steps")
            seen_post.add(check_id)
        encoded = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_REMAINING_GOAL_BYTES:
            raise RemainingGoalError(
                "RemainingGoal exceeds byte limit", error_code="payload_too_large"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": self.v,
            "skill_name": self.skill_name,
            "version": self.version,
            "digest": self.digest,
            "scope_hash": self.scope_hash,
            "next_step_index": self.next_step_index,
            "reason": self.reason,
            "verified_steps": [item.to_dict() for item in self.verified_steps],
            "remaining_steps": [item.to_dict() for item in self.remaining_steps],
            "post_checks": list(self.post_checks),
        }

    @classmethod
    def from_dict(cls, raw: Any) -> RemainingGoal:
        if not isinstance(raw, Mapping):
            raise RemainingGoalError("RemainingGoal must be an object", error_code="invalid_type")
        keys = set(raw.keys())
        unknown = keys - _REMAINING_GOAL_KEYS
        if unknown:
            raise RemainingGoalError(
                "RemainingGoal contains unknown keys", error_code="unknown_key"
            )
        missing = _REMAINING_GOAL_KEYS - keys
        if missing:
            raise RemainingGoalError(
                "RemainingGoal is missing required keys", error_code="missing_key"
            )
        raw_verified = raw["verified_steps"]
        raw_remaining = raw["remaining_steps"]
        raw_post = raw["post_checks"]
        if not isinstance(raw_verified, list):
            raise RemainingGoalError("verified_steps must be a list", error_code="invalid_type")
        if not isinstance(raw_remaining, list):
            raise RemainingGoalError("remaining_steps must be a list", error_code="invalid_type")
        if not isinstance(raw_post, list):
            raise RemainingGoalError("post_checks must be a list", error_code="invalid_type")
        if len(raw_verified) > MAX_REMAINING_GOAL_STEPS:
            raise RemainingGoalError("too many verified_steps", error_code="too_many_items")
        if len(raw_remaining) > MAX_REMAINING_GOAL_STEPS:
            raise RemainingGoalError("too many remaining_steps", error_code="too_many_items")
        if len(raw_post) > MAX_REMAINING_GOAL_POST_CHECKS:
            raise RemainingGoalError("too many post_checks", error_code="too_many_items")
        verified_items: list[VerifiedStepRef] = []
        for item in raw_verified:
            if not isinstance(item, Mapping):
                raise RemainingGoalError(
                    "verified_step must be an object", error_code="invalid_type"
                )
            item_keys = set(item.keys())
            if item_keys - _VERIFIED_STEP_KEYS:
                raise RemainingGoalError("verified_step has unknown keys", error_code="unknown_key")
            if _VERIFIED_STEP_KEYS - item_keys:
                raise RemainingGoalError("verified_step is missing keys", error_code="missing_key")
            verified_items.append(
                VerifiedStepRef(step_index=item["step_index"], check_id=item["check_id"])
            )
        remaining_items: list[RemainingStep] = []
        for item in raw_remaining:
            if not isinstance(item, Mapping):
                raise RemainingGoalError(
                    "remaining_step must be an object", error_code="invalid_type"
                )
            item_keys = set(item.keys())
            if item_keys - _REMAINING_STEP_KEYS:
                raise RemainingGoalError(
                    "remaining_step has unknown keys", error_code="unknown_key"
                )
            if _REMAINING_STEP_KEYS - item_keys:
                raise RemainingGoalError("remaining_step is missing keys", error_code="missing_key")
            remaining_items.append(
                RemainingStep(
                    step_index=item["step_index"],
                    op=item["op"],
                    anchor_id=item["anchor_id"],
                    check_id=item["check_id"],
                )
            )
        return cls(
            v=raw["v"],
            skill_name=raw["skill_name"],
            version=raw["version"],
            digest=raw["digest"],
            scope_hash=raw["scope_hash"],
            next_step_index=raw["next_step_index"],
            reason=raw["reason"],
            verified_steps=tuple(verified_items),
            remaining_steps=tuple(remaining_items),
            post_checks=tuple(raw_post),
        )


def parse_remaining_goal(payload: str | bytes | bytearray) -> RemainingGoal:
    """Strictly parse a raw UTF-8 JSON RemainingGoal payload."""
    if isinstance(payload, str):
        raw_bytes = payload.encode("utf-8")
    elif isinstance(payload, (bytes, bytearray)):
        raw_bytes = bytes(payload)
    else:
        raise RemainingGoalError("payload must be JSON bytes or text", error_code="invalid_type")
    if len(raw_bytes) > MAX_REMAINING_GOAL_BYTES:
        raise RemainingGoalError("RemainingGoal exceeds byte limit", error_code="payload_too_large")
    if b"\x00" in raw_bytes:
        raise RemainingGoalError("RemainingGoal must not contain NUL", error_code="null_byte")
    try:
        decoded = strict_json_loads(raw_bytes)
    except Exception as exc:
        msg = str(exc).lower()
        if "duplicate" in msg:
            raise RemainingGoalError("duplicate JSON key", error_code="duplicate_key") from exc
        if "nul" in msg:
            raise RemainingGoalError(
                "RemainingGoal must not contain NUL", error_code="null_byte"
            ) from exc
        raise RemainingGoalError("invalid JSON payload", error_code="invalid_json") from exc
    return RemainingGoal.from_dict(decoded)


def _build_remaining_goal(
    *,
    bundle: LoadedBundle,
    scope_hash_value: str,
    templates: tuple[Template, ...],
    receipts: list[StepReceipt],
    dispatched: int,
    step_index: int,
    reason: str,
) -> RemainingGoal | None:
    if reason not in DRIFT_REASONS:
        return None
    if not templates or step_index < 0 or step_index >= len(templates):
        return None
    if dispatched != step_index or len(receipts) != step_index:
        return None
    for index, receipt in enumerate(receipts):
        if receipt.step_index != index or receipt.state != "VERIFIED":
            return None
    try:
        verified_steps = tuple(
            VerifiedStepRef(step_index=tmpl.step_index, check_id=tmpl.check_name)
            for tmpl in templates[:step_index]
        )
        remaining_steps = tuple(
            RemainingStep(
                step_index=tmpl.step_index,
                op=tmpl.op.value,
                anchor_id=tmpl.anchor.id,
                check_id=tmpl.check_name,
            )
            for tmpl in templates[step_index:]
        )
        post_checks = tuple(name for name, _check in templates[-1].final_post_checks)
        return RemainingGoal(
            v=1,
            skill_name=bundle.name,
            version=bundle.version,
            digest=bundle.digest,
            scope_hash=scope_hash_value,
            next_step_index=step_index,
            reason=reason,
            verified_steps=verified_steps,
            remaining_steps=remaining_steps,
            post_checks=post_checks,
        )
    except RemainingGoalError:
        return None


@dataclass(frozen=True)
class SkillRunResult:
    status: RunStatus
    scope_hash: str
    digest: str | None
    skill_name: str | None
    version: int | None
    receipts: tuple[StepReceipt, ...]
    diagnostic: SkillDiagnostic | None = None
    reconciliation_required: bool = False
    planner_fallback_allowed: bool = False
    reconciled: bool = False
    dispatched: int = 0
    remaining_goal: RemainingGoal | None = None


@dataclass(frozen=True)
class ReconcileConfirmation:
    """Explicit affirmative result from an independent write reconciler."""

    action_id: str
    confirmed: bool
    evidence_ref: str

    def __post_init__(self) -> None:
        if not isinstance(self.action_id, str) or not is_opaque_id(self.action_id):
            raise ValueError("reconcile confirmation requires an opaque action_id")
        if type(self.confirmed) is not bool:
            raise ValueError("reconcile confirmation confirmed must be a boolean")
        if not isinstance(self.evidence_ref, str) or not is_resource_ref(self.evidence_ref):
            raise ValueError("reconcile confirmation requires an opaque evidence_ref")


ReconciliationConfirmation = ReconcileConfirmation


@dataclass(frozen=True)
class ReconciliationResult:
    confirmed: bool
    result: SkillRunResult
    detail: str = ""


@dataclass(frozen=True)
class _DispatchGateFailure(Exception):
    status: RunStatus
    reason: str
    code: str


@dataclass(frozen=True)
class SkillRuntimeContext:
    """Trusted local runtime inputs for matching, policy and reviewed metadata."""

    scope: Scope
    profile_version: str
    locale: str
    origin: str | None = None
    bundle_id: str | None = None
    app_build: str | None = None
    account_scope: str | None = None
    screen: str | None = None
    trusted_facts: Mapping[str, Any] = field(default_factory=dict)
    grant: Grant | None = None
    now_utc: datetime | str | Callable[[], datetime | str] | None = None
    policy_profile: PolicyProfile | Path | str | None = None
    reviewed_profile: str | None = None
    surface_origin: str | None = None
    watchdog: WatchdogHealth | None = None
    physical: bool = False
    attended: bool = True
    step_effects: Mapping[str, Effect | str] = field(default_factory=dict)
    grant_provider: Callable[[Task, Observation | None, Template], Grant | None] | None = None
    trusted_facts_provider: Callable[[Observation, Template | None], Mapping[str, Any]] | None = (
        None
    )
    surface_provider: Callable[[Intent, Observation, Template, Task], Surface] | None = None


@dataclass(frozen=True)
class MatchSnapshot:
    context: MatchContext
    rule_facts: Mapping[str, Any]
    evidence_facts: Mapping[str, Any]

    @property
    def facts(self) -> Mapping[str, Any]:
        """Observation evidence facts (never rule-authoritative)."""
        return self.evidence_facts


def _now_from_runtime(
    runtime: SkillRuntimeContext, *, now_utc: datetime | str | None = None
) -> datetime:
    if now_utc is not None:
        return parse_datetime_utc(now_utc)
    source = runtime.now_utc
    if source is None:
        return datetime.now(UTC)
    value = source() if callable(source) else source
    return parse_datetime_utc(value)


@dataclass(frozen=True)
class _ReviewedProfile:
    policy: PolicyProfile
    path: Path | None
    raw_targets: tuple[Mapping[str, Any], ...]
    raw_operations: Mapping[str, Mapping[str, Any]]


class _ReviewedProfileCache:
    _profiles: ClassVar[dict[str, _ReviewedProfile]] = {}

    @classmethod
    def _load_raw(cls, name: str) -> Mapping[str, Any]:
        try:
            path = resource_path(f"profiles/{name}.json")
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            raise KnowledgeValidationError("reviewed profile metadata is unavailable") from exc
        if not isinstance(raw, dict):
            raise KnowledgeValidationError("reviewed profile metadata is malformed")
        return cast(Mapping[str, Any], raw)

    @classmethod
    def for_task(cls, task_profile: str) -> _ReviewedProfile:
        cache_key = f"task:{task_profile}"
        cached = cls._profiles.get(cache_key)
        if cached is not None:
            return cached
        chosen: str | None = None
        for name in ("orders", "tools", "desktop", "base"):
            raw = cls._load_raw(name)
            aliases = raw.get("aliases", [])
            if raw.get("id") == task_profile or (
                isinstance(aliases, list) and task_profile in aliases
            ):
                chosen = name
                break
        if chosen is None:
            chosen = "base"
        resolved = cls.for_name(chosen)
        cls._profiles[cache_key] = resolved
        return resolved

    @classmethod
    def for_name(cls, name: str) -> _ReviewedProfile:
        cache_key = f"name:{name}"
        cached = cls._profiles.get(cache_key)
        if cached is not None:
            return cached
        raw = cls._load_raw(name)
        path = resource_path(f"profiles/{name}.json")
        policy = load_profile(path)
        targets = raw.get("targets", [])
        operations = raw.get("operations", [])
        if not isinstance(targets, list) or not isinstance(operations, list):
            raise KnowledgeValidationError("reviewed profile target metadata is malformed")
        operation_map: dict[str, Mapping[str, Any]] = {}
        for item in operations:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                operation_map[str(item["id"])] = cast(Mapping[str, Any], item)
        profile = _ReviewedProfile(
            policy=policy,
            path=path,
            raw_targets=tuple(
                cast(Mapping[str, Any], item) for item in targets if isinstance(item, dict)
            ),
            raw_operations=operation_map,
        )
        cls._profiles[cache_key] = profile
        return profile


def _slot_value(task: Task, slot_name: str) -> JsonScalar:
    slot = task.slots.get(slot_name)
    if slot is None:
        raise KnowledgeValidationError("task slot is not authorized")
    return slot.value


def _build_reviewed_surface(
    *,
    runtime: SkillRuntimeContext,
    bundle: LoadedBundle,
    observation: Observation,
    template: Template,
    intent: Intent,
    task: Task,
    controller: StopController,
    authority: PermitAuthority,
    now: datetime,
    snapshot: MatchSnapshot,
) -> Surface:
    if runtime.reviewed_profile is not None:
        reviewed = _ReviewedProfileCache.for_name(runtime.reviewed_profile)
    else:
        reviewed = _ReviewedProfileCache.for_task(task.profile)
    if runtime.policy_profile is not None:
        policy_setting = runtime.policy_profile
        if isinstance(policy_setting, PolicyProfile):
            policy = policy_setting
            policy_path: Path | None = None
        else:
            path = Path(policy_setting)
            policy = load_profile(path)
            policy_path = path
    else:
        policy = reviewed.policy
        policy_path = reviewed.path
    grant = snapshot.context.grant
    targets: dict[str, TargetSpec] = {}
    operations: dict[str, OperationSpec] = {}
    anchor_meta = {anchor.id: anchor for screen in bundle.map.screens for anchor in screen.anchors}
    binding = anchor_meta.get(template.anchor.id)
    target_def: Mapping[str, Any] | None = None
    if binding is not None and binding.operation is None:
        target_def = next(
            (
                item
                for item in reviewed.raw_targets
                if item.get("role") == binding.role and item.get("name") == binding.name
            ),
            None,
        )
    for node in observation.nodes:
        node_target_def = next(
            (
                item
                for item in reviewed.raw_targets
                if item.get("role") == node.role and item.get("name") == node.label
            ),
            None,
        )
        click_effect = None
        if node_target_def is not None and node_target_def.get("click_effect") is not None:
            click_effect = Effect(str(node_target_def["click_effect"]))
        tags = node_target_def.get("tags", []) if node_target_def is not None else []
        targets[node.ref] = TargetSpec(
            ref=node.ref,
            role=node.role,
            label=node.label,
            display_target=(
                str(node_target_def.get("id"))
                if node_target_def is not None and node_target_def.get("id")
                else node.label
            ),
            visible=node.visible,
            enabled=node.enabled,
            field_kind=(
                str(node_target_def.get("field_kind"))
                if node_target_def is not None and node_target_def.get("field_kind")
                else None
            ),
            click_effect=click_effect,
            tags=frozenset(str(item) for item in tags) if isinstance(tags, list) else frozenset(),
            form_submit=False,
            autosave=bool(node_target_def.get("autosave", False))
            if node_target_def is not None
            else False,
            reversible=bool(node_target_def.get("reversible", False))
            if node_target_def is not None
            else False,
        )
    if template.anchor.operation is not None:
        raw_op = reviewed.raw_operations.get(template.anchor.operation)
        if raw_op is None:
            raise KnowledgeValidationError("reviewed operation metadata is missing")
        effect = Effect(str(raw_op.get("effect")))
        operations[template.anchor.operation] = OperationSpec(
            id=template.anchor.operation,
            effect=effect,
            reversible=(effect == Effect.DRAFT),
            known_effect=bool(raw_op.get("known_effect", True)),
            tags=frozenset({str(raw_op.get("backend", "tool"))}),
            role="tool",
            parameters=tuple(template.anchor.params or ()),
        )
    elif binding is not None:
        anchor_id = binding.id
        screen_match = None
        try:
            screen_match = match_screen(
                bundle.map,
                observation,
                screen_id=None,
                facts=snapshot.facts,
                grant=grant,
            )
        except KnowledgeError:
            screen_match = None
        current_node: Node | None = None
        if screen_match is not None:
            resolved = screen_match.anchors.get(anchor_id)
            if resolved is not None:
                current_node = resolved.node
        if current_node is not None and target_def is not None:
            operation_id = target_def.get("operation")
            if not isinstance(operation_id, str):
                raise KnowledgeValidationError("reviewed target has no operation")
            raw_op = reviewed.raw_operations.get(operation_id)
            if raw_op is None:
                raise KnowledgeValidationError("reviewed operation metadata is missing")
            if template.op == StepOp.FILL:
                op_effect = (
                    Effect(str(target_def["fill_effect"]))
                    if target_def.get("fill_effect") is not None
                    else Effect.DRAFT
                )
                reversible = bool(target_def.get("reversible", False))
            elif template.op in (StepOp.CLICK, StepOp.INSPECT):
                op_effect = (
                    Effect(str(target_def["click_effect"]))
                    if target_def.get("click_effect") is not None
                    else Effect(str(raw_op.get("effect")))
                )
                reversible = False
            elif template.op == StepOp.PRESS:
                op_effect = (
                    Effect(str(target_def["press_effect"]))
                    if target_def.get("press_effect") is not None
                    else Effect(str(raw_op.get("effect")))
                )
                reversible = False
            elif template.op == StepOp.SCROLL:
                op_effect = Effect.READ
                reversible = False
            else:
                op_effect = Effect(str(raw_op.get("effect")))
                reversible = False
            operations[current_node.ref] = OperationSpec(
                id=operation_id,
                effect=op_effect,
                reversible=reversible,
                known_effect=bool(raw_op.get("known_effect", True)),
                tags=frozenset({str(raw_op.get("backend", "browser"))}),
                role=current_node.role,
                field_kind=(
                    str(target_def.get("field_kind"))
                    if target_def.get("field_kind") is not None
                    else None
                ),
                parameters=tuple(template.anchor.params or ()),
            )
    origin: str | None = None
    domain: str | None = None
    if observation.lane == Lane.BROWSER:
        origin = runtime.surface_origin
        if origin is None and len(runtime.scope.origins) >= 1:
            origin = runtime.scope.origins[0]
        if origin is not None:
            parsed = _parse_policy_origin(origin)
            if parsed is None:
                raise KnowledgeValidationError("browser surface origin is invalid")
            domain = parsed
    slot_bindings = {arg.name: arg.slot for arg in template.args}
    return Surface(
        scope=runtime.scope,
        account=runtime.scope.account,
        lane=observation.lane,
        surface=observation.surface,
        origin=origin,
        domain=domain,
        targets=targets,
        operations=operations,
        requested_rules=(),
        profile=policy,
        profile_path=policy_path,
        controller=controller,
        authority=authority,
        watchdog=runtime.watchdog or WatchdogHealth.managed_ready(),
        physical=runtime.physical or observation.lane == Lane.DESKTOP,
        attended=runtime.attended,
        unattended=not runtime.attended,
        slot_bindings=slot_bindings,
        resource_version=observation.revision,
        tags=frozenset(),
    )


def _base_effect_for_template(
    runtime: SkillRuntimeContext,
    template: Template,
    task: Task,
) -> Effect:
    override = runtime.step_effects.get(template.anchor.id)
    if override is None:
        override = runtime.step_effects.get(template.anchor.operation or "")
    if override is not None:
        try:
            return override if isinstance(override, Effect) else Effect(str(override))
        except ValueError as exc:
            raise KnowledgeValidationError("runtime step effect override is invalid") from exc
    reviewed = (
        _ReviewedProfileCache.for_name(runtime.reviewed_profile)
        if runtime.reviewed_profile is not None
        else _ReviewedProfileCache.for_task(task.profile)
    )
    if template.anchor.operation is not None:
        raw_op = reviewed.raw_operations.get(template.anchor.operation)
        if raw_op is not None and raw_op.get("effect") is not None:
            return Effect(str(raw_op["effect"]))
        return default_effect_for_op(template.op)
    if template.anchor.role is None or template.anchor.name is None:
        return default_effect_for_op(template.op)
    target_def = next(
        (
            item
            for item in reviewed.raw_targets
            if item.get("role") == template.anchor.role and item.get("name") == template.anchor.name
        ),
        None,
    )
    if target_def is not None:
        key = {
            StepOp.FILL: "fill_effect",
            StepOp.CLICK: "click_effect",
            StepOp.PRESS: "press_effect",
        }.get(template.op)
        if key is not None and target_def.get(key) is not None:
            return Effect(str(target_def[key]))
    if template.op == StepOp.INSPECT:
        return Effect.READ
    return default_effect_for_op(template.op)


def _parse_policy_origin(value: str) -> str | None:
    from urllib.parse import urlparse

    candidate = value.strip()
    if not candidate:
        return None
    if "://" not in candidate:
        candidate = "https://" + candidate
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    return parsed.hostname.lower()


def _typed_equal(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, (dict, list, tuple, set, bytes, bytearray)):
        return False
    return bool(actual == expected)


def _eval_fact_condition(actual_present: bool, actual: Any, op: CheckOp, expected: Any) -> bool:
    if op == CheckOp.EXISTS:
        return actual_present and actual is not None
    if op == CheckOp.ABSENT:
        return (not actual_present) or actual is None
    if not actual_present:
        return False
    if op == CheckOp.EQ:
        return _typed_equal(actual, expected)
    return isinstance(actual, str) and isinstance(expected, str) and expected in actual


def _make_contract_check(check: NamedCheck, task: Task) -> Check:
    assert (
        check.reader is not None
        and check.subject is not None
        and check.field is not None
        and check.op is not None
    )
    return Check(
        reader=check.reader,
        subject=check.subject,
        field=check.field,
        op=check.op,
        expected_slot=check.slot,
    )


def _expected_check_id(check: Check) -> str:
    candidate = f"{check.reader}.{check.field}"
    if is_opaque_id(candidate):
        return candidate
    return "check." + hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:16]


def _validate_verdict(
    verdict: Any,
    check: Check,
    *,
    not_before_ns: int | None,
    now_ns: int,
) -> tuple[bool, str]:
    if not isinstance(verdict, Verdict):
        return False, "reader_invalid_verdict"
    if verdict.check_id != _expected_check_id(check):
        return False, "verdict_check_id_mismatch"
    if not_before_ns is not None and verdict.observed_ns < not_before_ns:
        return False, "stale_verdict"
    if verdict.observed_ns > now_ns:
        return False, "future_verdict"
    if verdict.state != VerdictState.PASS:
        return False, f"reader_{verdict.state.value}"
    return True, "reader_pass"


async def _call_maybe_async(function: Callable[..., Any], *args: Any) -> Any:
    value = function(*args)
    if inspect.isawaitable(value):
        return await value
    return value


async def _maybe_await_value(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _evaluate_named_check(
    name: str,
    check: NamedCheck,
    *,
    bundle: LoadedBundle,
    observation: Observation | None,
    facts: Mapping[str, Any],
    task: Task,
    driver: Driver,
    deadline_ns: int,
    grant: Grant | None,
    not_before_ns: int | None = None,
    now_fn: Callable[[], int] | None = None,
) -> tuple[bool, str]:
    if check.kind == "fact":
        assert check.fact is not None and check.op is not None
        present = check.fact in facts
        actual = facts.get(check.fact)
        passed = _eval_fact_condition(present, actual, check.op, check.value)
        return passed, "fact_matches" if passed else "fact_mismatch"
    if check.kind == "anchor":
        assert check.anchor is not None and check.state is not None
        if observation is None:
            return False, "observation_missing"
        anchor = next(
            (
                item
                for screen in bundle.map.screens
                for item in screen.anchors
                if item.id == check.anchor
            ),
            None,
        )
        if anchor is None:
            return False, "anchor_undefined"
        try:
            match_anchor(anchor, observation, facts, grant=grant)
            present = True
        except KnowledgeMatchError as exc:
            if exc.reason != "missing_anchor":
                return False, exc.reason
            present = False
        passed = present if check.state == "present" else not present
        return passed, "anchor_state_matches" if passed else "anchor_state_mismatch"
    assert check.kind == "reader"
    contract_check = _make_contract_check(check, task)
    raw_verdict: Any
    try:
        raw_verdict = await driver.read(contract_check, deadline_ns)
    except StopRequested:
        raise
    except Exception:
        return False, "reader_unavailable"
    now_ns = now_fn() if now_fn is not None else (not_before_ns or 0)
    passed, reason = _validate_verdict(
        raw_verdict,
        contract_check,
        not_before_ns=not_before_ns,
        now_ns=now_ns,
    )
    return passed, reason


async def _evaluate_destination(
    destination: DestinationPredicate,
    *,
    name: str,
    bundle: LoadedBundle,
    screen_match: ScreenMatch,
    observation: Observation,
    facts: Mapping[str, Any],
    task: Task,
    driver: Driver,
    deadline_ns: int,
    grant: Grant | None,
    not_before_ns: int | None = None,
    now_fn: Callable[[], int] | None = None,
) -> tuple[bool, str]:
    if destination.screen is not None and screen_match.screen.id != destination.screen:
        return False, "destination_screen_mismatch"
    for key, expected in destination.facts.items():
        if key not in facts or not _typed_equal(facts[key], expected):
            return False, "destination_fact_mismatch"
    for anchor_id in destination.anchors:
        anchor = next(
            (
                item
                for screen in bundle.map.screens
                for item in screen.anchors
                if item.id == anchor_id
            ),
            None,
        )
        if anchor is None:
            return False, "destination_anchor_undefined"
        try:
            match_anchor(anchor, observation, facts, grant=grant)
        except KnowledgeMatchError:
            return False, "destination_anchor_missing"
    if destination.check is not None:
        named = bundle.map.checks.get(destination.check)
        if named is None:
            return False, "destination_check_undefined"
        passed, reason = await _evaluate_named_check(
            destination.check,
            named,
            bundle=bundle,
            observation=observation,
            facts=facts,
            task=task,
            driver=driver,
            deadline_ns=deadline_ns,
            grant=grant,
            not_before_ns=not_before_ns,
            now_fn=now_fn,
        )
        if not passed:
            return False, reason
    del name
    return True, "destination_ok"


class SkillExecutor:
    """Re-resolving, permit-gated executor for reviewed knowledge skills."""

    def __init__(
        self,
        registry: KnowledgeRegistry,
        *,
        runtime: SkillRuntimeContext,
        driver: Driver,
        contract_registry: Registry | None = None,
        controller: StopController | None = None,
        clock: Clock | None = None,
        authority: PermitAuthority | None = None,
        journal: Journal | None = None,
        approval_provider: Callable[[Intent, Any], Approval | None] | None = None,
        confirmation_provider: Callable[[Intent, Any, Any], Any] | None = None,
        write_reconciler: Callable[[SkillRunResult, StepReceipt], Any] | None = None,
    ) -> None:
        if not isinstance(registry, KnowledgeRegistry):
            raise KnowledgeValidationError("executor requires a KnowledgeRegistry")
        if not isinstance(runtime, SkillRuntimeContext):
            raise KnowledgeValidationError("executor requires a SkillRuntimeContext")
        if not isinstance(runtime.scope, Scope):
            raise KnowledgeScopeError("runtime context requires a validated Scope")
        self.registry = registry
        self.runtime = runtime
        self.scope = runtime.scope
        self.driver = driver
        self.contract_registry = contract_registry
        self._driver_has_policy_surface = callable(getattr(driver, "policy_surface", None))
        driver_controller = getattr(driver, "controller", None)
        driver_authority = getattr(driver, "authority", None)
        if controller is not None and not isinstance(controller, StopController):
            raise KnowledgeValidationError("controller must be a StopController")
        if isinstance(driver_controller, StopController):
            if controller is not None and controller is not driver_controller:
                raise KnowledgeValidationError(
                    "controller must be the concrete driver's controller"
                )
            self.controller = driver_controller
        elif controller is not None:
            self.controller = controller
        else:
            self.controller = StopController(clock=clock)
        if authority is not None and not isinstance(authority, PermitAuthority):
            raise KnowledgeValidationError("authority must be a PermitAuthority")
        if isinstance(driver_authority, PermitAuthority):
            if authority is not None and authority is not driver_authority:
                raise KnowledgeValidationError("authority must be the concrete driver's authority")
            if driver_authority.controller is not self.controller:
                raise KnowledgeValidationError(
                    "concrete driver authority belongs to another controller"
                )
            self.authority = driver_authority
        elif authority is not None:
            if authority.controller is not self.controller:
                raise KnowledgeValidationError("authority belongs to another controller")
            self.authority = authority
        else:
            self.authority = PermitAuthority(self.controller, clock=clock)
        self._driver_manages_dispatch = (
            self._driver_has_policy_surface
            and isinstance(driver_controller, StopController)
            and isinstance(driver_authority, PermitAuthority)
        )
        driver_journal = getattr(driver, "journal", None)
        if isinstance(driver_journal, Journal):
            if journal is not None and journal is not driver_journal:
                raise KnowledgeValidationError("only one receipt writer may be configured")
            self.journal: Journal | None = driver_journal
            self._driver_owns_journal = True
        else:
            if journal is not None and not isinstance(journal, Journal):
                raise KnowledgeValidationError("journal must be a ticket-04 Journal")
            self.journal = journal
            self._driver_owns_journal = False
        self._executor_owns_journal = self.journal is not None and not self._driver_owns_journal
        self.approval_provider = approval_provider
        self.confirmation_provider = confirmation_provider
        self.write_reconciler = write_reconciler
        self._local_wait_credit_ns = 0
        self._local_pause_budget_ns = 0
        self._guard: RuntimeGuard = registry.new_runtime_guard(self.scope)

    def _now_ns(self) -> int:
        value = self.controller.now_ns()
        if type(value) is not int or value < 0:
            raise KnowledgeError("monotonic clock returned an invalid time")
        return value

    def _wait_credit_ns(self) -> int:
        value = getattr(self, "_local_wait_credit_ns", 0)
        return value if type(value) is int and value > 0 else 0

    def _pause_budget_ns(self) -> int:
        value = getattr(self, "_local_pause_budget_ns", 0)
        return value if type(value) is int and value > 0 else 0

    def _snapshot(
        self,
        *,
        observation: Observation | None,
        template: Template | None,
        task: Task,
    ) -> MatchSnapshot:
        grant = self.runtime.grant
        if self.runtime.grant_provider is not None:
            provided = self.runtime.grant_provider(task, observation, template)  # type: ignore[arg-type]
            grant = provided if provided is not None else None
        trusted_facts: dict[str, Any] = dict(self.runtime.trusted_facts)
        if self.runtime.trusted_facts_provider is not None and observation is not None:
            extra = self.runtime.trusted_facts_provider(observation, template)
            if not isinstance(extra, Mapping):
                raise KnowledgeValidationError("trusted facts provider must return a mapping")
            trusted_facts.update(dict(extra))
        effective_now: datetime | str | None
        if self.runtime.now_utc is None:
            effective_now = datetime.now(UTC)
        elif callable(self.runtime.now_utc):
            effective_now = self.runtime.now_utc()
        else:
            effective_now = self.runtime.now_utc
        context = MatchContext(
            scope=self.scope,
            profile_version=self.runtime.profile_version,
            locale=self.runtime.locale,
            origin=self.runtime.origin,
            bundle_id=self.runtime.bundle_id,
            app_build=self.runtime.app_build,
            account_scope=self.runtime.account_scope,
            screen=self.runtime.screen,
            trusted_facts=trusted_facts,
            now_utc=effective_now,
            grant=grant,
        )
        rules_facts = rule_trusted_facts(context)
        evidence: Mapping[str, Any] = (
            observation_evidence_facts(context, observation) if observation is not None else {}
        )
        return MatchSnapshot(context=context, rule_facts=rules_facts, evidence_facts=evidence)

    def _result(
        self,
        *,
        status: RunStatus,
        digest: str | None = None,
        skill_name: str | None = None,
        version: int | None = None,
        receipts: list[StepReceipt] | None = None,
        diagnostic: SkillDiagnostic | None = None,
        reconciliation_required: bool = False,
        dispatched: int = 0,
        reconciled: bool = False,
        planner_fallback_allowed: bool = False,
        remaining_goal: RemainingGoal | None = None,
    ) -> SkillRunResult:
        return SkillRunResult(
            status=status,
            scope_hash=scope_hash(self.scope),
            digest=digest,
            skill_name=skill_name,
            version=version,
            receipts=tuple(receipts or ()),
            diagnostic=diagnostic,
            reconciliation_required=reconciliation_required,
            planner_fallback_allowed=planner_fallback_allowed,
            reconciled=reconciled,
            dispatched=dispatched,
            remaining_goal=remaining_goal,
        )

    def _diag(
        self,
        *,
        capability: str,
        reason: str,
        code: str,
        digest: str | None = None,
        step_index: int | None = None,
    ) -> SkillDiagnostic:
        return SkillDiagnostic(
            code=code,
            capability=capability,
            reason=reason,
            digest=digest,
            step_index=step_index,
        )

    async def _observe(self, deadline_ns: int) -> Observation:
        observation = await self.driver.observe(self.scope, deadline_ns)
        if not isinstance(observation, Observation):
            raise KnowledgeValidationError("driver returned an invalid observation")
        return observation

    def _check_observation_scope(self, observation: Observation, task: Task) -> None:
        if (
            observation.scope_id != self.scope.id
            or task.scope_id != self.scope.id
            or observation.scope_id != task.scope_id
        ):
            raise KnowledgeScopeError("observation/task/scope identifiers differ")

    def _active_bundle(self, app: str, name: str, digest: str) -> LoadedBundle:
        active = self.registry.active(self.scope, app, name)
        if active is None:
            raise KnowledgeDisabledError("skill is no longer active for this scope")
        if active.digest != digest:
            raise KnowledgeDisabledError("active skill digest changed mid-run")
        if active.status != BundleStatus.ACTIVE:
            raise KnowledgeDisabledError("skill is not active for this scope")
        return active

    def _journal_advance(
        self,
        receipt_id: str | None,
        current: str,
        next_state: str,
        evidence: Mapping[str, Any] | None = None,
    ) -> bool:
        if receipt_id is None or self.journal is None or not self._executor_owns_journal:
            return True
        try:
            self.journal.advance(
                receipt_id,
                ActionState(current),
                ActionState(next_state),
                dict(evidence) if evidence is not None else None,
            )
            return True
        except JournalError:
            return False

    def _journal_required_advance(
        self,
        receipt_id: str,
        current: str,
        next_state: str,
        evidence: Mapping[str, Any] | None = None,
    ) -> None:
        if self.journal is None or not self._executor_owns_journal:
            return
        try:
            self.journal.advance(
                receipt_id,
                ActionState(current),
                ActionState(next_state),
                dict(evidence) if evidence is not None else None,
            )
        except JournalError as exc:
            raise KnowledgeError("receipt state transition could not be persisted") from exc

    def _local_receipt(
        self,
        *,
        action_id: str,
        step_index: int,
        state: str,
        effect: str = "none",
        result: Result | None = None,
        evidence_ref: str | None = None,
        journal_receipt_id: str | None = None,
        intent_digest: str | None = None,
    ) -> StepReceipt:
        return StepReceipt(
            action_id=action_id,
            step_index=step_index,
            intent_digest=intent_digest,
            state=state,
            result_status=result.status.value if result is not None else None,
            result_code=result.code.value if result is not None else None,
            effect=effect,
            evidence_ref=evidence_ref,
            journal_receipt_id=journal_receipt_id,
        )

    async def run(
        self,
        task: Task,
        *,
        command: ExplicitSkillCommand,
    ) -> SkillRunResult:
        if not isinstance(task, Task):
            raise KnowledgeValidationError("run requires a validated Task")
        raw_command: Any = command
        if not isinstance(raw_command, ExplicitSkillCommand):
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability="skill.command",
                    reason="explicit_command_required",
                    code="REFUSAL",
                ),
            )
        if command.task_id != task.id or command.scope_id != self.scope.id:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=command.skill_name,
                    reason="command_scope_or_task_mismatch",
                    code="REFUSAL",
                ),
            )
        if task.scope_id != self.scope.id:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=command.skill_name,
                    reason="task_scope_mismatch",
                    code="MISMATCH",
                ),
            )
        start_epoch = self.controller.epoch
        try:
            self.controller.require_active(start_epoch)
        except StopRequested:
            return self._result(
                status=RunStatus.INTERRUPTED,
                diagnostic=self._diag(
                    capability=command.skill_name,
                    reason="stop_latched",
                    code="INTERRUPTED",
                ),
            )
        if self.controller.stopped:
            return self._result(
                status=RunStatus.INTERRUPTED,
                diagnostic=self._diag(
                    capability=command.skill_name,
                    reason="stop_latched",
                    code="INTERRUPTED",
                ),
            )
        scope_hash_value = scope_hash(self.scope)
        active_bundles = self.registry.active_bundles(self.scope)
        named_bundles = [
            bundle
            for bundle in active_bundles
            if bundle.name == command.skill_name
            and (command.digest is None or bundle.digest == command.digest)
        ]
        if not named_bundles:
            return self._result(
                status=RunStatus.DISABLED,
                diagnostic=self._diag(
                    capability=command.skill_name,
                    reason="no_active_verified_bundle",
                    code="BLOCKED",
                ),
                receipts=[],
            )
        if len(named_bundles) > 1:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=command.skill_name,
                    reason="ambiguous_active_bundle",
                    code="AMBIGUOUS",
                ),
            )
        bundle = named_bundles[0]
        if bundle.scope_hash != scope_hash_value:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=bundle.name,
                    reason="bundle_scope_mismatch",
                    code="MISMATCH",
                    digest=bundle.digest,
                ),
            )
        contract_registry: Registry = self.contract_registry or _MapContractRegistry(bundle.map)
        try:
            templates = compile_templates(bundle, task, contract_registry=contract_registry)
        except TaskNotVerifiableError:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=bundle.name,
                    reason="task_not_verifiable",
                    code="REFUSAL",
                    digest=bundle.digest,
                ),
            )
        except KnowledgeError as exc:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=bundle.name,
                    reason="compile_validation_failed",
                    code=str(exc.code.value),
                    digest=bundle.digest,
                ),
            )
        self._local_wait_credit_ns = 0
        start_ns = self._now_ns()
        overall_deadline_ns = start_ns + task.deadline_ms * 1_000_000
        initial_deadline = min(
            overall_deadline_ns,
            start_ns + min(MAX_STEP_TIMEOUT_MS, max(1, task.deadline_ms)) * 1_000_000,
        )
        try:
            observation = await self._observe(initial_deadline)
        except StopRequested:
            return self._result(
                status=RunStatus.INTERRUPTED,
                diagnostic=self._diag(
                    capability=bundle.name,
                    reason="stop_latched",
                    code="INTERRUPTED",
                    digest=bundle.digest,
                ),
            )
        except Exception:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=bundle.name,
                    reason="observation_unavailable",
                    code="UNAVAILABLE",
                    digest=bundle.digest,
                ),
            )
        try:
            self._check_observation_scope(observation, task)
            snapshot = self._snapshot(observation=observation, template=None, task=task)
            matcher = KnowledgeMatcher(self.registry, scope=self.scope, context=snapshot.context)
            candidate = matcher.require_unique(
                task, observation, command=command, context=snapshot.context
            )
        except KnowledgeMatchError as exc:
            if exc.reason == "no_match":
                try:
                    entry_screen = match_screen(
                        bundle.map,
                        observation,
                        screen_id=None,
                        facts=snapshot.evidence_facts,
                        grant=snapshot.context.grant,
                    )
                    if entry_screen.screen.id != bundle.skill.entry:
                        with contextlib.suppress(KnowledgeError):
                            self.registry.disable(
                                bundle.digest,
                                scope=self.scope,
                                reason="missing_precondition",
                                capability=self._guard,
                            )
                        return self._result(
                            status=RunStatus.DISABLED,
                            digest=bundle.digest,
                            skill_name=bundle.name,
                            version=bundle.version,
                            diagnostic=self._diag(
                                capability=bundle.name,
                                reason="missing_precondition",
                                code="BLOCKED",
                                digest=bundle.digest,
                            ),
                            remaining_goal=_build_remaining_goal(
                                bundle=bundle,
                                scope_hash_value=scope_hash_value,
                                templates=templates,
                                receipts=[],
                                dispatched=0,
                                step_index=0,
                                reason="entry_mismatch",
                            ),
                        )
                except KnowledgeMatchError as inner:
                    if inner.reason in DRIFT_REASONS:
                        with contextlib.suppress(KnowledgeError):
                            self.registry.disable(
                                bundle.digest,
                                scope=self.scope,
                                reason="missing_precondition",
                                capability=self._guard,
                            )
                        return self._result(
                            status=RunStatus.DISABLED,
                            digest=bundle.digest,
                            skill_name=bundle.name,
                            version=bundle.version,
                            diagnostic=self._diag(
                                capability=bundle.name,
                                reason="missing_precondition",
                                code="BLOCKED",
                                digest=bundle.digest,
                            ),
                            remaining_goal=_build_remaining_goal(
                                bundle=bundle,
                                scope_hash_value=scope_hash_value,
                                templates=templates,
                                receipts=[],
                                dispatched=0,
                                step_index=0,
                                reason=inner.reason,
                            ),
                        )
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=bundle.name,
                    reason=exc.reason,
                    code=str(exc.code.value),
                    digest=bundle.digest,
                ),
            )
        except KnowledgeError as exc:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=bundle.name,
                    reason="runtime_context_invalid",
                    code=str(exc.code.value),
                    digest=bundle.digest,
                ),
            )
        if candidate.digest != bundle.digest:
            return self._result(
                status=RunStatus.REFUSED,
                diagnostic=self._diag(
                    capability=bundle.name,
                    reason="explicit_command_digest_mismatch",
                    code="STALE",
                    digest=bundle.digest,
                ),
            )
        receipts: list[StepReceipt] = []
        dispatched = 0
        current_screen = bundle.skill.entry
        last_observation = observation
        any_write_possible = False

        def fail_with(
            status: RunStatus,
            *,
            capability: str,
            reason: str,
            code: str,
            step_index: int | None = None,
            reconciliation_required: bool = False,
            remaining_goal: RemainingGoal | None = None,
        ) -> SkillRunResult:
            return self._result(
                status=status,
                digest=bundle.digest,
                skill_name=bundle.name,
                version=bundle.version,
                receipts=receipts,
                diagnostic=self._diag(
                    capability=capability,
                    reason=reason,
                    code=code,
                    digest=bundle.digest,
                    step_index=step_index,
                ),
                reconciliation_required=reconciliation_required,
                dispatched=dispatched,
                planner_fallback_allowed=False,
                remaining_goal=remaining_goal,
            )

        def fail_gate(reason: str, template: Template, step_index: int) -> SkillRunResult:
            status, code = self._gate_status_code(reason)
            if reason == "rule_expired":
                with contextlib.suppress(KnowledgeError):
                    self.registry.disable(
                        bundle.digest,
                        scope=self.scope,
                        reason="rule_expired",
                        capability=self._guard,
                    )
            reconciliation = any_write_possible or status == RunStatus.QUARANTINED
            return fail_with(
                status,
                capability=template.capability,
                reason=reason,
                code=code,
                step_index=step_index,
                reconciliation_required=reconciliation
                if status == RunStatus.QUARANTINED
                else False,
            )

        for template in templates:
            step_index = template.step_index
            try:
                self.controller.require_active(start_epoch)
            except StopRequested:
                return fail_with(
                    RunStatus.INTERRUPTED,
                    capability=template.capability,
                    reason="stop_latched",
                    code="INTERRUPTED",
                    step_index=step_index,
                )
            now_ns = self._now_ns()
            effective_overall_ns = overall_deadline_ns + self._wait_credit_ns()
            if now_ns > effective_overall_ns:
                return fail_with(
                    RunStatus.TIMEOUT,
                    capability=template.capability,
                    reason="task_deadline_elapsed",
                    code="TIMEOUT",
                    step_index=step_index,
                )
            remaining_ns = effective_overall_ns - now_ns
            step_timeout_ns = min(
                MAX_STEP_TIMEOUT_MS * 1_000_000,
                template.timeout_ms * 1_000_000,
                remaining_ns,
            )
            step_deadline_ns = now_ns + max(0, step_timeout_ns)
            step_credit_at_start = self._wait_credit_ns()
            try:
                bundle_now = self._active_bundle(bundle.app, bundle.name, bundle.digest)
                if scope_hash(self.scope) != bundle_now.scope_hash:
                    raise KnowledgeScopeError("scope hash changed mid-run")
            except KnowledgeQuarantinedError:
                return self._result(
                    status=RunStatus.QUARANTINED,
                    digest=bundle.digest,
                    skill_name=bundle.name,
                    version=bundle.version,
                    receipts=receipts,
                    diagnostic=self._diag(
                        capability=template.capability,
                        reason="version_quarantined",
                        code="UNCERTAIN",
                        digest=bundle.digest,
                        step_index=step_index,
                    ),
                    reconciliation_required=any_write_possible,
                    dispatched=dispatched,
                    planner_fallback_allowed=False,
                )
            except KnowledgeDisabledError:
                return fail_with(
                    RunStatus.DISABLED,
                    capability=template.capability,
                    reason="version_disabled_or_revoked",
                    code="BLOCKED",
                    step_index=step_index,
                )
            except KnowledgeIntegrityError:
                return fail_with(
                    RunStatus.DISABLED,
                    capability=template.capability,
                    reason="digest_integrity_failure",
                    code="MISMATCH",
                    step_index=step_index,
                )
            except KnowledgeScopeError:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="scope_mismatch",
                    code="MISMATCH",
                    step_index=step_index,
                )
            try:
                pre_snapshot = self._snapshot(
                    observation=last_observation, template=template, task=task
                )
            except KnowledgeError:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="runtime_context_invalid",
                    code="INVALID",
                    step_index=step_index,
                )
            grant_now = pre_snapshot.context.grant
            if grant_now is not None and (
                grant_now.revoked or grant_now.denied or not grant_now.allows_skill(bundle.name)
            ):
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="grant_revoked",
                    code="REFUSAL",
                    step_index=step_index,
                )
            try:
                expired_now = rules_expired(
                    bundle.rules,
                    _now_from_runtime(self.runtime, now_utc=pre_snapshot.context.now_utc),
                )
            except KnowledgeError:
                expired_now = ()
            if expired_now:
                with contextlib.suppress(KnowledgeError):
                    self.registry.disable(
                        bundle.digest,
                        scope=self.scope,
                        reason="rule_expired",
                        capability=self._guard,
                    )
                return fail_with(
                    RunStatus.DISABLED,
                    capability=template.capability,
                    reason="rule_expired",
                    code="REFUSAL",
                    step_index=step_index,
                )
            rule_eval = evaluate_rules(
                bundle.rules,
                scope_hash=scope_hash(self.scope),
                trusted_facts=pre_snapshot.rule_facts,
                now_utc=pre_snapshot.context.now_utc,
                map_checks=bundle.map.checks,
            )
            if not rule_eval.allowed:
                return fail_with(
                    RunStatus.BLOCKED,
                    capability=template.capability,
                    reason=rule_eval.reasons[0] if rule_eval.reasons else "rule_blocked",
                    code="REFUSAL",
                    step_index=step_index,
                )
            try:
                observation = await self._observe(step_deadline_ns)
            except StopRequested:
                return fail_with(
                    RunStatus.INTERRUPTED,
                    capability=template.capability,
                    reason="stop_latched",
                    code="INTERRUPTED",
                    step_index=step_index,
                )
            except Exception:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="observation_unavailable",
                    code="UNAVAILABLE",
                    step_index=step_index,
                )
            try:
                self._check_observation_scope(observation, task)
            except KnowledgeScopeError:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="scope_mismatch",
                    code="MISMATCH",
                    step_index=step_index,
                )
            try:
                snapshot = self._snapshot(observation=observation, template=template, task=task)
            except KnowledgeError:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="runtime_context_invalid",
                    code="INVALID",
                    step_index=step_index,
                )
            grant_now = snapshot.context.grant
            if grant_now is not None and (
                grant_now.revoked
                or grant_now.denied
                or not grant_now.allows_skill(bundle.name)
                or not grant_now.allows_operation(template.anchor.operation or bundle.name)
            ):
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="grant_revoked",
                    code="REFUSAL",
                    step_index=step_index,
                )
            rule_eval = evaluate_rules(
                bundle.rules,
                scope_hash=scope_hash(self.scope),
                trusted_facts=snapshot.rule_facts,
                now_utc=snapshot.context.now_utc,
                map_checks=bundle.map.checks,
            )
            if not rule_eval.allowed:
                return fail_with(
                    RunStatus.BLOCKED,
                    capability=template.capability,
                    reason=rule_eval.reasons[0] if rule_eval.reasons else "rule_blocked",
                    code="REFUSAL",
                    step_index=step_index,
                )
            try:
                screen_match = match_screen(
                    bundle.map,
                    observation,
                    screen_id=current_screen,
                    facts=snapshot.evidence_facts,
                    grant=snapshot.context.grant,
                )
                if screen_match.screen.id != current_screen:
                    raise KnowledgeMatchError(
                        "current screen differs from expected", reason="entry_mismatch"
                    )
                binding = screen_match.anchors.get(template.anchor.id)
                if binding is None:
                    raise KnowledgeMatchError("required anchor missing", reason="missing_anchor")
                step = template.to_step(screen_match)
            except KnowledgeMatchError as exc:
                if exc.reason in DRIFT_REASONS:
                    with contextlib.suppress(KnowledgeError):
                        self.registry.disable(
                            bundle.digest,
                            scope=self.scope,
                            reason="missing_precondition",
                            capability=self._guard,
                        )
                    return fail_with(
                        RunStatus.DISABLED,
                        capability=template.capability,
                        reason="missing_precondition",
                        code="BLOCKED",
                        step_index=step_index,
                        remaining_goal=_build_remaining_goal(
                            bundle=bundle,
                            scope_hash_value=scope_hash_value,
                            templates=templates,
                            receipts=receipts,
                            dispatched=dispatched,
                            step_index=step_index,
                            reason=exc.reason,
                        ),
                    )
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason=exc.reason,
                    code="STALE",
                    step_index=step_index,
                )
            # Resolve freshly through the concrete driver (sync or async) and
            # use its bound Intent unchanged for bound-equality safety.
            resolve_start_ns = self._now_ns()
            resolve_remaining_ns = overall_deadline_ns + self._wait_credit_ns() - resolve_start_ns
            if resolve_remaining_ns <= 0:
                return fail_with(
                    RunStatus.TIMEOUT,
                    capability=template.capability,
                    reason="task_deadline_elapsed",
                    code="TIMEOUT",
                    step_index=step_index,
                )
            resolve_active_timeout_ns = min(
                MAX_STEP_TIMEOUT_MS * 1_000_000,
                template.timeout_ms * 1_000_000,
                resolve_remaining_ns,
            )
            pause_budget_ns = self._pause_budget_ns()
            resolve_timeout_ns = resolve_active_timeout_ns + pause_budget_ns
            resolve_deadline_ms = max(1, resolve_timeout_ns // 1_000_000)
            resolve_task = task.model_copy(update={"deadline_ms": resolve_deadline_ms})
            try:
                raw_driver_intent = self.driver.resolve(step, observation, resolve_task)
                driver_intent = await _maybe_await_value(raw_driver_intent)
                if not isinstance(driver_intent, Intent):
                    raise KnowledgeValidationError("driver resolve returned an invalid Intent")
                expected_bindings: dict[str, Any] = {}
                for arg in template.args:
                    slot = task.slots.get(arg.slot)
                    if slot is None:
                        raise KnowledgeValidationError("step binding slot is not authorized")
                    expected_bindings[arg.name] = slot.value
                if (
                    driver_intent.op != step.op
                    or driver_intent.target != step.target
                    or dict(driver_intent.bindings) != expected_bindings
                    or driver_intent.scope_id != task.scope_id
                    or driver_intent.revision != observation.revision
                    or driver_intent.lane != observation.lane
                    or driver_intent.run_id != observation.run_id
                    or driver_intent.epoch != start_epoch
                ):
                    return fail_with(
                        RunStatus.REFUSED,
                        capability=template.capability,
                        reason="resolution_authority_mismatch",
                        code="MISMATCH",
                        step_index=step_index,
                    )
                if self._driver_manages_dispatch:
                    intent = driver_intent
                    now_after_resolve = self._now_ns()
                    if intent.deadline_ns > min(
                        overall_deadline_ns + self._pause_budget_ns(),
                        now_after_resolve
                        + MAX_STEP_TIMEOUT_MS * 1_000_000
                        + 20_000_000
                        + self._pause_budget_ns(),
                    ):
                        return fail_with(
                            RunStatus.REFUSED,
                            capability=template.capability,
                            reason="resolution_deadline_invalid",
                            code="INVALID",
                            step_index=step_index,
                        )
                else:
                    base_effect = _base_effect_for_template(self.runtime, template, task)
                    intent = resolve_intent(
                        step,
                        observation,
                        task,
                        registry=contract_registry,
                        epoch=start_epoch,
                        action_id=driver_intent.action_id,
                        deadline_ns=resolve_start_ns + resolve_timeout_ns,
                        effect=base_effect,
                        before=template.before_checks,
                        after=template.after_checks,
                    )
            except StopRequested:
                return fail_with(
                    RunStatus.INTERRUPTED,
                    capability=template.capability,
                    reason="interrupted",
                    code="INTERRUPTED",
                    step_index=step_index,
                )
            except (KnowledgeError, DeskAgentError, Exception):
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="resolution_rejected",
                    code="INVALID",
                    step_index=step_index,
                )
            intent_credit_at_resolve = self._wait_credit_ns()

            def _extended_deadlines(
                *,
                intent_base: Intent = intent,
                step_deadline_base: int = step_deadline_ns,
                step_credit_base: int = step_credit_at_start,
                intent_credit_base: int = intent_credit_at_resolve,
            ) -> tuple[int, int, Intent]:
                credit_now = self._wait_credit_ns()
                overall_now = overall_deadline_ns + credit_now
                step_now = step_deadline_base + max(0, credit_now - step_credit_base)
                del intent_credit_base
                return overall_now, step_now, intent_base

            try:
                if self._driver_has_policy_surface:
                    raw_surface = self.driver.policy_surface(  # type: ignore[attr-defined]
                        observation, self.scope, intent, task
                    )
                    surface = await _maybe_await_value(raw_surface)
                elif self.runtime.surface_provider is not None:
                    raw_surface = self.runtime.surface_provider(intent, observation, template, task)
                    surface = await _maybe_await_value(raw_surface)
                else:
                    surface = _build_reviewed_surface(
                        runtime=self.runtime,
                        bundle=bundle,
                        observation=observation,
                        template=template,
                        intent=intent,
                        task=task,
                        controller=self.controller,
                        authority=self.authority,
                        now=_now_from_runtime(self.runtime, now_utc=snapshot.context.now_utc),
                        snapshot=snapshot,
                    )
                if not isinstance(surface, Surface):
                    raise KnowledgeValidationError("surface provider returned invalid Surface")
                decision = classify(intent, task, surface)
            except KnowledgeError:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="policy_surface_unavailable",
                    code="UNAVAILABLE",
                    step_index=step_index,
                )
            except DeskAgentError:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="policy_refused",
                    code="REFUSAL",
                    step_index=step_index,
                )
            except Exception:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="policy_surface_unavailable",
                    code="UNAVAILABLE",
                    step_index=step_index,
                )
            if not decision.allowed:
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason=decision.reason,
                    code="REFUSAL",
                    step_index=step_index,
                )
            confirmed_rule = False
            verified_additional: set[str] = set()

            async def satisfy_requirements(
                step_observation: Observation = observation,
                step_template: Template = template,
                step_intent: Intent = intent,
                step_decision: Any = decision,
                step_verified: set[str] = verified_additional,
                step_deadline_ns: int | None = None,
                step_timeout_ns_local: int = step_timeout_ns,
            ) -> tuple[bool, str]:
                nonlocal snapshot, rule_eval, confirmed_rule
                if step_deadline_ns is None:
                    _ext_overall, _ext_step, _ext_intent = _extended_deadlines()
                    effective_step_deadline = min(
                        _ext_step,
                        _ext_overall,
                        _ext_intent.deadline_ns if self._driver_manages_dispatch else _ext_step,
                    )
                else:
                    effective_step_deadline = step_deadline_ns
                for _attempt in range(3):
                    try:
                        snapshot = self._snapshot(
                            observation=step_observation, template=step_template, task=task
                        )
                    except KnowledgeError:
                        return False, "runtime_context_invalid"
                    grant_now = snapshot.context.grant
                    if grant_now is not None and (
                        grant_now.revoked
                        or grant_now.denied
                        or not grant_now.allows_skill(bundle.name)
                        or not grant_now.allows_operation(
                            step_template.anchor.operation or bundle.name
                        )
                    ):
                        return False, "grant_revoked"
                    try:
                        expired_now = rules_expired(
                            bundle.rules,
                            _now_from_runtime(self.runtime, now_utc=snapshot.context.now_utc),
                        )
                    except KnowledgeError:
                        return False, "runtime_context_invalid"
                    if expired_now:
                        return False, "rule_expired"
                    rule_eval = evaluate_rules(
                        bundle.rules,
                        scope_hash=scope_hash(self.scope),
                        trusted_facts=snapshot.rule_facts,
                        now_utc=snapshot.context.now_utc,
                        map_checks=bundle.map.checks,
                    )
                    if not rule_eval.allowed:
                        return (
                            False,
                            rule_eval.reasons[0] if rule_eval.reasons else "rule_blocked",
                        )
                    for additional in rule_eval.additional_checks:
                        if additional in step_verified:
                            continue
                        named_check = bundle.map.checks.get(additional)
                        if named_check is None:
                            return False, "rule_check_not_registered"
                        try:
                            passed, why = await _evaluate_named_check(
                                additional,
                                named_check,
                                bundle=bundle,
                                observation=step_observation,
                                facts=snapshot.evidence_facts,
                                task=task,
                                driver=self.driver,
                                deadline_ns=min(
                                    effective_step_deadline,
                                    self._now_ns() + step_timeout_ns_local,
                                ),
                                grant=snapshot.context.grant,
                                not_before_ns=step_observation.observed_ns,
                                now_fn=self._now_ns,
                            )
                        except StopRequested:
                            return False, "stop_latched"
                        if not passed:
                            return False, why
                        step_verified.add(additional)
                    if rule_eval.requires_confirmation and not confirmed_rule:
                        if self.confirmation_provider is None:
                            return False, "local_confirmation_required"
                        try:
                            ok = await _call_maybe_async(
                                self.confirmation_provider, step_intent, step_decision, rule_eval
                            )
                        except StopRequested:
                            return False, "stop_latched"
                        except Exception:
                            ok = False
                        if ok is not True:
                            return False, "local_confirmation_required"
                        confirmed_rule = True
                        continue
                    return True, ""
                return False, "rule_requirements_changed"

            ok, why = await satisfy_requirements()
            if not ok:
                return fail_gate(why, template, step_index)
            approval: Approval | None = None
            if decision.requires_approval:
                if self.approval_provider is None:
                    return fail_with(
                        RunStatus.BLOCKED,
                        capability=template.capability,
                        reason="approval_required",
                        code="REFUSAL",
                        step_index=step_index,
                    )
                try:
                    approval = await _call_maybe_async(self.approval_provider, intent, decision)
                except StopRequested:
                    return fail_with(
                        RunStatus.INTERRUPTED,
                        capability=template.capability,
                        reason="stop_latched",
                        code="INTERRUPTED",
                        step_index=step_index,
                    )
                except Exception:
                    approval = None
                if not isinstance(approval, Approval):
                    return fail_with(
                        RunStatus.BLOCKED,
                        capability=template.capability,
                        reason="approval_required",
                        code="REFUSAL",
                        step_index=step_index,
                    )
            ok, why = await satisfy_requirements()
            if not ok:
                return fail_gate(why, template, step_index)
            _gate_overall, _gate_step, _gate_intent = _extended_deadlines()
            gate_ok, gate_reason = self._final_dispatch_gate(
                bundle=bundle,
                task=task,
                template=template,
                observation=observation,
                intent=_gate_intent,
                start_epoch=start_epoch,
                overall_deadline_ns=_gate_overall,
                step_deadline_ns=_gate_step,
                confirmed_rule=confirmed_rule,
                verified_additional=verified_additional,
            )
            if not gate_ok and gate_reason is not None:
                return fail_gate(gate_reason, template, step_index)
            journal_id: str | None = None
            journal_owner_receipt_id: str | None = None
            if self._executor_owns_journal and self.journal is not None:
                try:
                    journal_receipt = self.journal.begin(
                        intent,
                        profile=bundle.name.split(".", 1)[0],
                        policy_rev=decision.policy_revision,
                    )
                    journal_id = str(journal_receipt.id)
                    journal_owner_receipt_id = journal_id
                except JournalError:
                    return fail_with(
                        RunStatus.BLOCKED,
                        capability=template.capability,
                        reason="receipt_persist_failed",
                        code="BLOCKED",
                        step_index=step_index,
                    )
            elif self._driver_owns_journal:
                journal_owner_receipt_id = intent.action_id
            local_receipt = self._local_receipt(
                action_id=intent.action_id,
                step_index=step_index,
                state="PREPARED",
                journal_receipt_id=journal_owner_receipt_id,
            )
            receipts.append(local_receipt)
            try:
                permit = authorize(
                    intent,
                    approval if decision.requires_approval else None,
                    decision=decision,
                    authority=self.authority,
                )
            except StopRequested:
                self._journal_fail(journal_id, local_receipt, receipts, step_index)
                return fail_with(
                    RunStatus.INTERRUPTED,
                    capability=template.capability,
                    reason="stop_latched",
                    code="INTERRUPTED",
                    step_index=step_index,
                )
            except (PermitError, ApprovalError, PolicyDenied, SafetyError):
                self._journal_fail(journal_id, local_receipt, receipts, step_index)
                return fail_with(
                    RunStatus.REFUSED,
                    capability=template.capability,
                    reason="permit_refused",
                    code="REFUSAL",
                    step_index=step_index,
                )
            any_write_possible = any_write_possible or decision.effect in (
                Effect.DRAFT,
                Effect.COMMIT,
            )
            dispatch_attempted = False
            dispatch_start_ns = self._now_ns()
            if self._driver_manages_dispatch:
                _gate_overall, _gate_step, _gate_intent = _extended_deadlines()
                gate_ok, gate_reason = self._final_dispatch_gate(
                    bundle=bundle,
                    task=task,
                    template=template,
                    observation=observation,
                    intent=_gate_intent,
                    start_epoch=start_epoch,
                    overall_deadline_ns=_gate_overall,
                    step_deadline_ns=_gate_step,
                    confirmed_rule=confirmed_rule,
                    verified_additional=verified_additional,
                )
                if not gate_ok and gate_reason is not None:
                    self._journal_fail(journal_id, local_receipt, receipts, step_index)
                    return fail_gate(gate_reason, template, step_index)
                if self._executor_owns_journal and journal_id is not None:
                    try:
                        self._journal_required_advance(journal_id, "PREPARED", "ISSUING")
                    except KnowledgeError:
                        self._journal_fail(journal_id, local_receipt, receipts, step_index)
                        return fail_with(
                            RunStatus.BLOCKED,
                            capability=template.capability,
                            reason="receipt_persist_failed",
                            code="BLOCKED",
                            step_index=step_index,
                        )
                try:
                    dispatch_attempted = True
                    raw_result = self.driver.dispatch(intent, permit)
                    result = await _maybe_await_value(raw_result)
                except StopRequested:
                    if dispatch_attempted:
                        any_write_possible = True
                        self._replace_receipt(receipts, local_receipt, state="UNCERTAIN")
                        self._journal_advance(
                            journal_id, "ISSUING", "UNCERTAIN", {"reason": "uncertain"}
                        )
                        self._quarantine(bundle)
                        return fail_with(
                            RunStatus.QUARANTINED,
                            capability=template.capability,
                            reason="interrupted_after_dispatch",
                            code="INTERRUPTED",
                            step_index=step_index,
                            reconciliation_required=True,
                        )
                    self._journal_fail(journal_id, local_receipt, receipts, step_index)
                    return fail_with(
                        RunStatus.INTERRUPTED,
                        capability=template.capability,
                        reason="stop_latched",
                        code="INTERRUPTED",
                        step_index=step_index,
                    )
                except Exception:
                    if dispatch_attempted:
                        any_write_possible = True
                        self._replace_receipt(receipts, local_receipt, state="UNCERTAIN")
                        self._journal_advance(
                            journal_id, "ISSUING", "UNCERTAIN", {"reason": "uncertain"}
                        )
                        self._quarantine(bundle)
                        return fail_with(
                            RunStatus.QUARANTINED,
                            capability=template.capability,
                            reason="dispatch_exception",
                            code="UNCERTAIN",
                            step_index=step_index,
                            reconciliation_required=True,
                        )
                    self._journal_fail(journal_id, local_receipt, receipts, step_index)
                    return fail_with(
                        RunStatus.REFUSED,
                        capability=template.capability,
                        reason="dispatch_not_started",
                        code="REFUSAL",
                        step_index=step_index,
                    )
            else:
                gate_failure: list[tuple[RunStatus, str, str]] = []

                async def start(
                    step_template: Template = template,
                    step_observation: Observation = observation,
                    step_intent: Intent = intent,
                    step_overall_deadline: int | None = None,
                    step_step_deadline: int | None = None,
                    step_confirmed: bool = confirmed_rule,
                    step_verified: set[str] = verified_additional,
                    step_journal: str | None = journal_id,
                    step_permit: object = permit,
                    step_gate_failure: list[tuple[RunStatus, str, str]] = gate_failure,
                ) -> Result:
                    nonlocal dispatch_attempted
                    _gate_overall, _gate_step, _gate_intent = _extended_deadlines()
                    gate_ok, gate_reason = self._final_dispatch_gate(
                        bundle=bundle,
                        task=task,
                        template=step_template,
                        observation=step_observation,
                        intent=_gate_intent,
                        start_epoch=start_epoch,
                        overall_deadline_ns=(
                            step_overall_deadline
                            if step_overall_deadline is not None
                            else _gate_overall
                        ),
                        step_deadline_ns=(
                            step_step_deadline if step_step_deadline is not None else _gate_step
                        ),
                        confirmed_rule=step_confirmed,
                        verified_additional=step_verified,
                    )
                    if not gate_ok and gate_reason is not None:
                        status, code = self._gate_status_code(gate_reason)
                        step_gate_failure.append((status, gate_reason, code))
                        raise _DispatchGateFailure(status, gate_reason, code)
                    self.controller.require_active(step_intent.epoch)
                    if step_journal is not None:
                        self._journal_required_advance(step_journal, "PREPARED", "ISSUING")
                    self.controller.require_active(step_intent.epoch)
                    dispatch_attempted = True
                    raw = self.driver.dispatch(step_intent, step_permit)
                    return cast(Result, await _maybe_await_value(raw))

                try:
                    result = await DispatchGate(self.controller, self.authority).handoff_async(
                        intent, permit, start
                    )
                except _DispatchGateFailure:
                    self._journal_fail(journal_id, local_receipt, receipts, step_index)
                    if gate_failure:
                        status, reason_text, code = gate_failure[0]
                        return fail_with(
                            status,
                            capability=template.capability,
                            reason=reason_text,
                            code=code,
                            step_index=step_index,
                            reconciliation_required=(
                                status == RunStatus.QUARANTINED and any_write_possible
                            ),
                        )
                    return fail_with(
                        RunStatus.BLOCKED,
                        capability=template.capability,
                        reason="dispatch_gate_refused",
                        code="REFUSAL",
                        step_index=step_index,
                    )
                except StopRequested:
                    if dispatch_attempted:
                        any_write_possible = True
                        self._replace_receipt(receipts, local_receipt, state="UNCERTAIN")
                        self._journal_advance(
                            journal_id, "ISSUING", "UNCERTAIN", {"reason": "uncertain"}
                        )
                        self._quarantine(bundle)
                        return fail_with(
                            RunStatus.QUARANTINED,
                            capability=template.capability,
                            reason="interrupted_after_dispatch",
                            code="INTERRUPTED",
                            step_index=step_index,
                            reconciliation_required=True,
                        )
                    self._journal_fail(journal_id, local_receipt, receipts, step_index)
                    return fail_with(
                        RunStatus.INTERRUPTED,
                        capability=template.capability,
                        reason="stop_latched",
                        code="INTERRUPTED",
                        step_index=step_index,
                    )
                except Exception:
                    if dispatch_attempted:
                        any_write_possible = True
                        self._replace_receipt(receipts, local_receipt, state="UNCERTAIN")
                        self._journal_advance(
                            journal_id, "ISSUING", "UNCERTAIN", {"reason": "uncertain"}
                        )
                        self._quarantine(bundle)
                        return fail_with(
                            RunStatus.QUARANTINED,
                            capability=template.capability,
                            reason="dispatch_exception",
                            code="UNCERTAIN",
                            step_index=step_index,
                            reconciliation_required=True,
                        )
                    self._journal_fail(journal_id, local_receipt, receipts, step_index)
                    return fail_with(
                        RunStatus.REFUSED,
                        capability=template.capability,
                        reason="dispatch_not_started",
                        code="REFUSAL",
                        step_index=step_index,
                    )
            dispatched += 1
            if not isinstance(result, Result) or result.action_id != intent.action_id:
                self._replace_receipt(receipts, local_receipt, state="UNCERTAIN")
                self._journal_advance(
                    journal_id, "ISSUING", "UNCERTAIN", {"reason": "invalid_result"}
                )
                self._quarantine(bundle)
                return fail_with(
                    RunStatus.QUARANTINED,
                    capability=template.capability,
                    reason="invalid_driver_result",
                    code="UNCERTAIN",
                    step_index=step_index,
                    reconciliation_required=any_write_possible,
                )
            effect_text = decision.effect.value
            journal_effect = result.effect.value
            if result.status == ResultStatus.OK:
                if (
                    self._executor_owns_journal
                    and journal_id is not None
                    and not self._journal_advance(
                        journal_id,
                        "ISSUING",
                        "ACK",
                        {"code": "OK", "effect": journal_effect, "outcome": "ack"},
                    )
                ):
                    self._replace_receipt(
                        receipts,
                        local_receipt,
                        state="UNCERTAIN",
                        effect=effect_text,
                        result=result,
                    )
                    self._quarantine(bundle)
                    return fail_with(
                        RunStatus.QUARANTINED,
                        capability=template.capability,
                        reason="durable_ack_failed",
                        code="UNCERTAIN",
                        step_index=step_index,
                        reconciliation_required=True,
                    )
                self._replace_receipt(
                    receipts,
                    local_receipt,
                    state="ACK",
                    effect=effect_text,
                    result=result,
                    evidence_ref=result.evidence_ref,
                )
                await asyncio_sleep_zero()
            else:
                if result.status == ResultStatus.REFUSED:
                    if self._executor_owns_journal and journal_id is not None:
                        if not self._journal_advance(
                            journal_id,
                            "ISSUING",
                            "ACK",
                            {
                                "code": result.code.value,
                                "effect": "none",
                                "outcome": "refused",
                            },
                        ):
                            self._replace_receipt(
                                receipts, local_receipt, state="UNCERTAIN", result=result
                            )
                            self._quarantine(bundle)
                            return fail_with(
                                RunStatus.QUARANTINED,
                                capability=template.capability,
                                reason="durable_ack_failed",
                                code="UNCERTAIN",
                                step_index=step_index,
                                reconciliation_required=True,
                            )
                        if not self._journal_advance(
                            journal_id,
                            "ACK",
                            "FAILED",
                            {
                                "read_back": True,
                                "evidence_ref": (
                                    f"skill:{bundle.name}:refused:"
                                    f"{intent.action_id.replace('-', '')[:16]}"
                                ),
                                "reason": "refused",
                                "code": result.code.value,
                                "effect": "none",
                                "outcome": "failed",
                            },
                        ):
                            self._replace_receipt(
                                receipts, local_receipt, state="BLOCKED", result=result
                            )
                            self._quarantine(bundle)
                            return fail_with(
                                RunStatus.QUARANTINED,
                                capability=template.capability,
                                reason="durable_verification_failed",
                                code="UNCERTAIN",
                                step_index=step_index,
                                reconciliation_required=True,
                            )
                    self._replace_receipt(
                        receipts,
                        local_receipt,
                        state="FAILED",
                        effect="none",
                        result=result,
                    )
                    return fail_with(
                        RunStatus.REFUSED,
                        capability=template.capability,
                        reason="driver_refused",
                        code=result.code.value,
                        step_index=step_index,
                    )
                if self._executor_owns_journal and journal_id is not None:
                    self._journal_advance(
                        journal_id,
                        "ISSUING",
                        "UNCERTAIN",
                        {"reason": "unknown_effect", "code": result.code.value},
                    )
                self._replace_receipt(
                    receipts,
                    local_receipt,
                    state="UNCERTAIN",
                    effect=effect_text,
                    result=result,
                )
                self._quarantine(bundle)
                return fail_with(
                    RunStatus.QUARANTINED,
                    capability=template.capability,
                    reason="uncertain_effect_requires_reconciliation",
                    code="UNCERTAIN",
                    step_index=step_index,
                    reconciliation_required=True,
                )
            # Verify the step postcondition against a fresh post-dispatch observation.
            try:
                (
                    step_check_ok,
                    _step_check_reason,
                    fresh_observation,
                ) = await self._verify_step_check(
                    template.check_name,
                    template.check,
                    bundle=bundle,
                    current_observation=observation,
                    task=task,
                    driver=self.driver,
                    step_deadline_ns=min(
                        _extended_deadlines()[2].deadline_ns,
                        _extended_deadlines()[0],
                        _extended_deadlines()[1],
                    )
                    if self._driver_manages_dispatch
                    else min(_extended_deadlines()[0], _extended_deadlines()[1]),
                    grant=snapshot.context.grant,
                    not_before_ns=dispatch_start_ns,
                )
            except StopRequested:
                self._replace_receipt(receipts, local_receipt, state="UNCERTAIN")
                self._quarantine(bundle)
                return fail_with(
                    RunStatus.QUARANTINED,
                    capability=template.capability,
                    reason="interrupted_during_verification",
                    code="INTERRUPTED",
                    step_index=step_index,
                    reconciliation_required=True,
                )
            fresh_snapshot: MatchSnapshot | None = None
            if fresh_observation is not None:
                try:
                    fresh_snapshot = self._snapshot(
                        observation=fresh_observation, template=template, task=task
                    )
                except KnowledgeError:
                    step_check_ok = False
                    _step_check_reason = "fresh_context_invalid"
            if step_check_ok and template.transition is not None:
                if fresh_observation is None:
                    step_check_ok = False
                    _step_check_reason = "fresh_observation_unavailable"
                elif (
                    fresh_observation.id == observation.id
                    and fresh_observation.revision <= observation.revision
                ):
                    step_check_ok = False
                    _step_check_reason = "transition_requires_new_observation"
                else:
                    assert fresh_snapshot is not None
                    try:
                        fresh_screen = match_screen(
                            bundle.map,
                            fresh_observation,
                            screen_id=None,
                            facts=fresh_snapshot.evidence_facts,
                            grant=fresh_snapshot.context.grant,
                        )
                        if fresh_screen.screen.id != template.transition.to_screen:
                            step_check_ok = False
                        elif template.transition.predicate is not None:
                            ok, why = await _evaluate_destination(
                                template.transition.predicate,
                                name=template.transition.destination_name or "destination",
                                bundle=bundle,
                                screen_match=fresh_screen,
                                observation=fresh_observation,
                                facts=fresh_snapshot.evidence_facts,
                                task=task,
                                driver=self.driver,
                                deadline_ns=min(
                                    overall_deadline_ns + self._wait_credit_ns(),
                                    self._now_ns() + step_timeout_ns,
                                ),
                                grant=fresh_snapshot.context.grant,
                                not_before_ns=dispatch_start_ns,
                                now_fn=self._now_ns,
                            )
                            if not ok:
                                step_check_ok = False
                                del why
                    except KnowledgeMatchError:
                        step_check_ok = False
                    except KnowledgeError:
                        step_check_ok = False
            final_ok = True
            verify_observation = fresh_observation or observation
            verify_facts = (
                fresh_snapshot.evidence_facts
                if fresh_snapshot is not None
                else snapshot.evidence_facts
            )
            if step_check_ok and template.is_final:
                for post_name, post_check in template.final_post_checks:
                    try:
                        passed, why = await _evaluate_named_check(
                            post_name,
                            post_check,
                            bundle=bundle,
                            observation=verify_observation,
                            facts=verify_facts,
                            task=task,
                            driver=self.driver,
                            deadline_ns=min(
                                overall_deadline_ns + self._wait_credit_ns(),
                                self._now_ns() + step_timeout_ns,
                            ),
                            grant=snapshot.context.grant,
                            not_before_ns=dispatch_start_ns,
                            now_fn=self._now_ns,
                        )
                    except StopRequested:
                        self._replace_receipt(receipts, local_receipt, state="UNCERTAIN")
                        self._quarantine(bundle)
                        return fail_with(
                            RunStatus.QUARANTINED,
                            capability=template.capability,
                            reason="interrupted_during_verification",
                            code="INTERRUPTED",
                            step_index=step_index,
                            reconciliation_required=True,
                        )
                    if not passed:
                        final_ok = False
                        del why
                        break
                if final_ok:
                    for task_check in template.final_task_checks:
                        try:
                            raw_verdict = self.driver.read(
                                task_check,
                                min(
                                    overall_deadline_ns + self._wait_credit_ns(),
                                    self._now_ns() + step_timeout_ns,
                                ),
                            )
                            verdict = await _maybe_await_value(raw_verdict)
                        except StopRequested:
                            self._replace_receipt(receipts, local_receipt, state="UNCERTAIN")
                            self._quarantine(bundle)
                            return fail_with(
                                RunStatus.QUARANTINED,
                                capability=template.capability,
                                reason="interrupted_during_verification",
                                code="INTERRUPTED",
                                step_index=step_index,
                                reconciliation_required=True,
                            )
                        except Exception:
                            verdict = None
                        passed, _why = _validate_verdict(
                            verdict,
                            task_check,
                            not_before_ns=dispatch_start_ns,
                            now_ns=self._now_ns(),
                        )
                        if not passed:
                            final_ok = False
                            break
            if not step_check_ok or not final_ok:
                self._mark_receipt_blocked(
                    local_intent=intent, local_receipt=local_receipt, receipts=receipts
                )
                self._quarantine(bundle)
                return fail_with(
                    RunStatus.QUARANTINED,
                    capability=template.capability,
                    reason="unexpected_postcondition",
                    code="UNCERTAIN",
                    step_index=step_index,
                    reconciliation_required=any_write_possible,
                )
            evidence_ref = (
                result.evidence_ref
                or f"skill:{bundle.name}:{intent.action_id.replace('-', '')[:16]}"
            )
            if (
                self._executor_owns_journal
                and journal_id is not None
                and not self._journal_advance(
                    journal_id,
                    "ACK",
                    "VERIFIED",
                    {
                        "read_back": True,
                        "evidence_ref": evidence_ref,
                        "code": "OK",
                        "effect": journal_effect,
                        "outcome": "verified",
                    },
                )
            ):
                self._mark_receipt_blocked(
                    local_intent=intent,
                    local_receipt=local_receipt,
                    receipts=receipts,
                )
                self._quarantine(bundle)
                return fail_with(
                    RunStatus.QUARANTINED,
                    capability=template.capability,
                    reason="durable_verification_failed",
                    code="UNCERTAIN",
                    step_index=step_index,
                    reconciliation_required=True,
                )
            self._replace_receipt(
                receipts,
                local_receipt,
                state="VERIFIED",
                effect=effect_text,
                result=result,
                evidence_ref=evidence_ref,
            )
            self.controller.reconcile_issued(intent.action_id, outcome="verified")
            if template.transition is not None:
                current_screen = template.transition.to_screen
            last_observation = verify_observation
        return self._result(
            status=RunStatus.VERIFIED,
            digest=bundle.digest,
            skill_name=bundle.name,
            version=bundle.version,
            receipts=receipts,
            dispatched=dispatched,
            planner_fallback_allowed=False,
        )

    def _gate_status_code(self, reason: str) -> tuple[RunStatus, str]:
        if reason == "stop_latched":
            return RunStatus.INTERRUPTED, "INTERRUPTED"
        if reason in ("deadline_elapsed", "task_deadline_elapsed"):
            return RunStatus.TIMEOUT, "TIMEOUT"
        if reason == "version_quarantined":
            return RunStatus.QUARANTINED, "UNCERTAIN"
        if reason == "version_disabled_or_revoked":
            return RunStatus.DISABLED, "BLOCKED"
        if reason == "digest_integrity_failure":
            return RunStatus.DISABLED, "MISMATCH"
        if reason == "scope_mismatch":
            return RunStatus.REFUSED, "MISMATCH"
        if reason == "grant_revoked":
            return RunStatus.REFUSED, "REFUSAL"
        if reason == "rule_expired":
            return RunStatus.DISABLED, "REFUSAL"
        if reason == "runtime_context_invalid":
            return RunStatus.REFUSED, "INVALID"
        return RunStatus.BLOCKED, "REFUSAL"

    def _final_dispatch_gate(
        self,
        *,
        bundle: LoadedBundle,
        task: Task,
        template: Template,
        observation: Observation,
        intent: Intent,
        start_epoch: int,
        overall_deadline_ns: int,
        step_deadline_ns: int,
        confirmed_rule: bool,
        verified_additional: set[str],
    ) -> tuple[bool, str | None]:
        try:
            self.controller.require_active(start_epoch)
        except StopRequested:
            return False, "stop_latched"
        now_ns = self._now_ns()
        if now_ns > min(intent.deadline_ns, overall_deadline_ns, step_deadline_ns):
            return False, "deadline_elapsed"
        try:
            active = self._active_bundle(bundle.app, bundle.name, bundle.digest)
            if active.scope_hash != scope_hash(self.scope):
                return False, "scope_mismatch"
        except KnowledgeQuarantinedError:
            return False, "version_quarantined"
        except KnowledgeDisabledError:
            return False, "version_disabled_or_revoked"
        except KnowledgeIntegrityError:
            return False, "digest_integrity_failure"
        except KnowledgeScopeError:
            return False, "scope_mismatch"
        except KnowledgeError:
            return False, "version_disabled_or_revoked"
        try:
            self._check_observation_scope(observation, task)
            snapshot = self._snapshot(observation=observation, template=template, task=task)
        except KnowledgeScopeError:
            return False, "scope_mismatch"
        except KnowledgeError:
            return False, "runtime_context_invalid"
        grant_now = snapshot.context.grant
        if grant_now is not None and (
            grant_now.revoked
            or grant_now.denied
            or not grant_now.allows_skill(bundle.name)
            or not grant_now.allows_operation(template.anchor.operation or bundle.name)
        ):
            return False, "grant_revoked"
        try:
            expired_now = rules_expired(
                bundle.rules,
                _now_from_runtime(self.runtime, now_utc=snapshot.context.now_utc),
            )
        except KnowledgeError:
            return False, "runtime_context_invalid"
        if expired_now:
            return False, "rule_expired"
        rule_eval = evaluate_rules(
            bundle.rules,
            scope_hash=scope_hash(self.scope),
            trusted_facts=snapshot.rule_facts,
            now_utc=snapshot.context.now_utc,
            map_checks=bundle.map.checks,
        )
        if not rule_eval.allowed:
            return False, (rule_eval.reasons[0] if rule_eval.reasons else "rule_blocked")
        if rule_eval.requires_confirmation and not confirmed_rule:
            return False, "local_confirmation_required"
        if any(check not in verified_additional for check in rule_eval.additional_checks):
            return False, "rule_check_required"
        return True, None

    async def _verify_step_check(
        self,
        check_name: str,
        check: NamedCheck,
        *,
        bundle: LoadedBundle,
        current_observation: Observation,
        task: Task,
        driver: Driver,
        step_deadline_ns: int,
        grant: Grant | None,
        not_before_ns: int,
    ) -> tuple[bool, str, Observation | None]:
        del current_observation
        fresh_deadline = min(step_deadline_ns, self._now_ns() + MAX_STEP_TIMEOUT_MS * 1_000_000)
        try:
            raw_observation = self.driver.observe(self.scope, fresh_deadline)
            observation = await _maybe_await_value(raw_observation)
            if not isinstance(observation, Observation):
                raise KnowledgeValidationError("driver returned an invalid observation")
            self._check_observation_scope(observation, task)
        except StopRequested:
            raise
        except Exception:
            return False, "fresh_observation_unavailable", None
        fresh_snapshot = self._snapshot(observation=observation, template=None, task=task)
        passed, reason = await _evaluate_named_check(
            check_name,
            check,
            bundle=bundle,
            observation=observation,
            facts=fresh_snapshot.evidence_facts,
            task=task,
            driver=driver,
            deadline_ns=min(step_deadline_ns, self._now_ns() + MAX_STEP_TIMEOUT_MS * 1_000_000),
            grant=grant,
            not_before_ns=not_before_ns,
            now_fn=self._now_ns,
        )
        return passed, reason, observation

    def _replace_receipt(
        self,
        receipts: list[StepReceipt],
        old: StepReceipt,
        *,
        state: str,
        effect: str | None = None,
        result: Result | None = None,
        evidence_ref: str | None = None,
        intent_digest: str | None = None,
    ) -> None:
        for index, current in enumerate(receipts):
            if current.action_id == old.action_id and current.step_index == old.step_index:
                receipts[index] = replace(
                    current,
                    state=state,
                    effect=current.effect if effect is None else effect,
                    result_status=(
                        result.status.value if result is not None else current.result_status
                    ),
                    result_code=result.code.value if result is not None else current.result_code,
                    evidence_ref=(
                        evidence_ref if evidence_ref is not None else current.evidence_ref
                    ),
                    intent_digest=(
                        intent_digest if intent_digest is not None else current.intent_digest
                    ),
                )
                return

    def _journal_fail(
        self,
        journal_id: str | None,
        local_receipt: StepReceipt,
        receipts: list[StepReceipt],
        step_index: int,
    ) -> None:
        del step_index
        journal_ok = True
        if journal_id is not None:
            journal_ok = self._journal_advance(
                journal_id,
                "PREPARED",
                "FAILED",
                {"reason": "refused", "code": "REFUSAL"},
            )
        self._replace_receipt(receipts, local_receipt, state="FAILED" if journal_ok else "BLOCKED")

    def _mark_receipt_blocked(
        self,
        *,
        local_intent: Intent,
        local_receipt: StepReceipt,
        receipts: list[StepReceipt],
    ) -> None:
        del local_intent
        self._replace_receipt(receipts, local_receipt, state="BLOCKED")

    def _quarantine(self, bundle: LoadedBundle) -> None:
        with contextlib.suppress(KnowledgeError):
            self.registry.quarantine(
                bundle.digest,
                scope=self.scope,
                reason="unexpected_postcondition",
                capability=self._guard,
            )

    def _journals_configured(self) -> bool:
        return self.journal is not None

    def _coerce_confirmation(
        self, value: Any, receipt: StepReceipt
    ) -> ReconcileConfirmation | None:
        if isinstance(value, ReconcileConfirmation):
            if value.action_id != receipt.action_id or value.confirmed is not True:
                return None
            return value
        if value is True and not self._journals_configured():
            return ReconcileConfirmation(
                action_id=receipt.action_id,
                confirmed=True,
                evidence_ref="reconcile:confirmed",
            )
        return None

    def _durable_journal_check(
        self,
        confirmation: ReconcileConfirmation,
        *,
        executor_owned: bool,
    ) -> tuple[bool, str]:
        if self.journal is None:
            return True, ""
        try:
            receipt = self.journal.get_receipt(confirmation.action_id)
        except JournalError:
            return False, "durable journal receipt is unavailable"
        if executor_owned and receipt.state in (
            ActionState.ISSUING,
            ActionState.ACK,
            ActionState.UNCERTAIN,
        ):
            try:
                receipt = self.journal.advance(
                    receipt.id,
                    receipt.state,
                    ActionState.VERIFIED,
                    {
                        "read_back": True,
                        "evidence_ref": confirmation.evidence_ref,
                        "code": "OK",
                        "effect": "confirmed",
                        "outcome": "verified",
                    },
                )
            except JournalError:
                return False, "durable verification evidence could not be recorded"
        if receipt.state not in (ActionState.VERIFIED, ActionState.FAILED):
            return False, "durable journal receipt is not terminal"
        if receipt.check_ref is None or not receipt.check_ref:
            return False, "durable terminal receipt has no evidence reference"
        if (
            executor_owned
            and receipt.state == ActionState.VERIFIED
            and receipt.check_ref != confirmation.evidence_ref
        ):
            return False, "durable terminal evidence does not match confirmation"
        return True, ""

    async def reconcile(
        self,
        result: SkillRunResult,
        *,
        reconciler: Callable[[SkillRunResult, StepReceipt], Any] | None = None,
    ) -> ReconciliationResult:
        """Reconcile every outstanding action before allowing planning fallback."""
        if not result.reconciliation_required:
            return ReconciliationResult(
                confirmed=False,
                result=result,
                detail="reconciliation is not required",
            )
        function = reconciler or self.write_reconciler
        if function is None:
            return ReconciliationResult(
                confirmed=False,
                result=result,
                detail="no independent write reconciler is configured",
            )
        outstanding = [
            receipt
            for receipt in result.receipts
            if receipt.state in ("PREPARED", "ISSUING", "ACK", "UNCERTAIN", "BLOCKED")
        ]
        if not outstanding:
            return ReconciliationResult(
                confirmed=False,
                result=result,
                detail="no outstanding receipt requires reconciliation",
            )
        confirmations: list[ReconcileConfirmation] = []
        for receipt in outstanding:
            try:
                candidate = function(result, receipt)
                if inspect.isawaitable(candidate):
                    candidate = await candidate
            except Exception:
                return ReconciliationResult(
                    confirmed=False,
                    result=result,
                    detail="reconciler failed closed",
                )
            confirmation = self._coerce_confirmation(candidate, receipt)
            if confirmation is None:
                return ReconciliationResult(
                    confirmed=False,
                    result=result,
                    detail="explicit affirmative reconciliation confirmation is required",
                )
            confirmations.append(confirmation)
        for confirmation in confirmations:
            ok, detail = self._durable_journal_check(
                confirmation, executor_owned=self._executor_owns_journal
            )
            if not ok:
                return ReconciliationResult(confirmed=False, result=result, detail=detail)
        for receipt in outstanding:
            self.controller.reconcile_issued(receipt.action_id, outcome="reconciled")
        updated = replace(
            result,
            reconciliation_required=False,
            planner_fallback_allowed=True,
            reconciled=True,
        )
        return ReconciliationResult(confirmed=True, result=updated, detail="confirmed")


async def asyncio_sleep_zero() -> None:
    """Yield once so cooperative cancellation/trip hooks can run at boundaries."""
    import asyncio

    await asyncio.sleep(0)


async def run_skill(
    registry: KnowledgeRegistry,
    *,
    runtime: SkillRuntimeContext,
    driver: Driver,
    task: Task,
    command: ExplicitSkillCommand,
    contract_registry: Registry | None = None,
    controller: StopController | None = None,
    clock: Clock | None = None,
    authority: PermitAuthority | None = None,
    journal: Journal | None = None,
    approval_provider: Callable[[Intent, Any], Approval | None] | None = None,
    confirmation_provider: Callable[[Intent, Any, Any], bool] | None = None,
    write_reconciler: Callable[[SkillRunResult, StepReceipt], Any] | None = None,
) -> SkillRunResult:
    executor = SkillExecutor(
        registry,
        runtime=runtime,
        driver=driver,
        contract_registry=contract_registry,
        controller=controller,
        clock=clock,
        authority=authority,
        journal=journal,
        approval_provider=approval_provider,
        confirmation_provider=confirmation_provider,
        write_reconciler=write_reconciler,
    )
    return await executor.run(task, command=command)
