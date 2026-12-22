"""Explicit consented, value-free verified demonstration capture (ticket 13).

Capture is off by default and only starts for one explicitly consented local
session.  The in-memory verified event emitted by the controller is reduced to
the exact allowlisted trace fields; no slot values, screenshots, DOM copies,
coordinates, typed text or secrets are ever accepted or persisted.  Records
are stored in an owner-only (0700/0600) private store with a seven-day expiry
and immediate purge on consent withdrawal or source deletion.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import ValidationError

from ..contracts.actions import Step, StepOp
from ..contracts.errors import DeskAgentError, ErrorCode
from ..contracts.types import (
    Observation,
    Scope,
    SlotKind,
    SlotOrigin,
    Task,
    format_rfc3339_utc,
    parse_rfc3339_utc,
)
from ..contracts.types import (
    WireModel as _WireModelBase,
)
from ..knowledge.registry import scope_hash
from ..knowledge.schema import MapDocument, canonical_json_bytes
from ..knowledge.validate import parse_strict_json
from ..state.db import (
    FILE_MODE,
    _ensure_secure_file,
    _make_secure_directory,
    _require_secure_stat,
    default_data_dir,
)

__all__ = [
    "CAPTURE_RETENTION_DAYS",
    "TRACE_FIELDS",
    "TRACE_SCHEMA_VERSION",
    "CaptureConsent",
    "CaptureIndicator",
    "CaptureManager",
    "CaptureSession",
    "CaptureStatus",
    "DeletedSourceReport",
    "LearningBlockedError",
    "LearningConflictError",
    "LearningError",
    "LearningIntegrityError",
    "LearningNotFoundError",
    "LearningPermissionError",
    "LearningStorageError",
    "LearningStore",
    "LearningValidationError",
    "ProposalSummary",
    "StoredTrace",
    "TraceAdmission",
    "TraceRecord",
    "VerifiedRunEvent",
    "build_capture_step",
    "capture_entry_signature",
    "default_learning_root",
    "derive_trace_id",
    "mint_capture_consent",
    "parse_trace_record",
    "validate_event",
    "withdraw_report_to_dict",
]

CAPTURE_RETENTION_DAYS = 7
TRACE_SCHEMA_VERSION = 1
STORE_SCHEMA_VERSION = 2
TRACE_FIELDS = frozenset(
    {
        "scope_hash",
        "family",
        "profile_rev",
        "entry_signature",
        "ordered_op_ids",
        "semantic_anchor_ids",
        "slot_names",
        "slot_types",
        "check_ids",
        "transition_keys",
        "trace_id",
    }
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
_SAFE_TRANSITION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@=<>-]{0,255}$")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_EVAL_TAG_TOKENS = frozenset(
    {"eval", "evaluation", "holdout", "adversarial", "release-eval", "benchmark-eval"}
)
_SLOT_TYPES = ("text", "int", "bool", "resource")
_EFFECTS = frozenset({"read", "draft", "commit"})
_DESTINATION_ARG_NAMES = frozenset(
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


class LearningError(DeskAgentError):
    """Base error for capture, mining, replay, promotion and rollback."""

    code = ErrorCode.INVALID


class LearningValidationError(LearningError):
    """A trace, event, proposal or command argument failed strict validation."""


class LearningIntegrityError(LearningError):
    """Stored private bytes failed integrity, canonical or schema verification."""

    code = ErrorCode.MISMATCH


class LearningPermissionError(LearningError):
    """A trusted local capability or explicit consent was missing or invalid."""

    code = ErrorCode.REFUSAL


class LearningNotFoundError(LearningError):
    """No trace, proposal, learned bundle or approval target exists."""

    code = ErrorCode.STALE


class LearningStorageError(LearningError):
    """Private learning storage could not be created, read or updated."""

    code = ErrorCode.UNAVAILABLE


class LearningBlockedError(LearningError):
    """A capture, replay, review or activation gate refused the operation."""

    code = ErrorCode.BLOCKED


class LearningConflictError(LearningError):
    """A stale review, concurrent activation or conflicting record was detected."""

    code = ErrorCode.STALE


def default_learning_root() -> Path:
    return default_data_dir() / "learning"


def _now_utc(clock: Callable[[], datetime] | None) -> datetime:
    value = clock() if clock is not None else datetime.now(UTC)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise LearningValidationError("learning clock must return timezone-aware UTC")
    if value.utcoffset() != UTC.utcoffset(value):
        raise LearningValidationError("learning clock must return UTC")
    return value.astimezone(UTC)


def _check_safe_token(value: Any, *, label: str, max_len: int = 128) -> str:
    if (
        not isinstance(value, str)
        or len(value) > max_len
        or not value.strip()
        or "\x00" in value
        or _SAFE_TOKEN_RE.fullmatch(value) is None
    ):
        raise LearningValidationError(f"{label} must be a safe short token")
    return value


def _check_slot_type(value: Any) -> str:
    if not isinstance(value, str) or value not in _SLOT_TYPES:
        raise LearningValidationError("slot types must be text, int, bool or resource")
    return value


def _check_str_list(
    value: Any,
    *,
    label: str,
    max_items: int = 12,
    allow_empty: bool = False,
    unique: bool = False,
) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise LearningValidationError(f"{label} must be a list")
    items = list(value)
    if not items and not allow_empty:
        raise LearningValidationError(f"{label} must not be empty")
    if len(items) > max_items:
        raise LearningValidationError(f"{label} exceeds {max_items} entries")
    cleaned: list[str] = []
    for item in items:
        cleaned.append(_check_safe_token(item, label=label))
    if unique and len(set(cleaned)) != len(cleaned):
        raise LearningValidationError(f"{label} entries must be unique")
    return cleaned


def _reject_extra_fields(data: Mapping[str, Any], allowed: frozenset[str], *, label: str) -> None:
    extra = sorted(set(data) - set(allowed))
    if extra:
        raise LearningValidationError(f"{label} contains unsupported fields")


def _validate_trace_parts(
    data: Mapping[str, Any], *, require_trace_id: bool = True
) -> dict[str, Any]:
    allowed = TRACE_FIELDS if require_trace_id else TRACE_FIELDS - {"trace_id"}
    _reject_extra_fields(data, allowed, label="trace")
    cleaned: dict[str, Any] = {}
    scope_value = data.get("scope_hash")
    if not isinstance(scope_value, str) or _HEX64_RE.fullmatch(scope_value) is None:
        raise LearningValidationError("scope_hash must be lowercase sha256")
    cleaned["scope_hash"] = scope_value
    family = data.get("family")
    if not isinstance(family, str) or _SAFE_TOKEN_RE.fullmatch(family) is None:
        raise LearningValidationError("family must be a safe token")
    cleaned["family"] = family
    cleaned["profile_rev"] = _check_safe_token(data.get("profile_rev"), label="profile_rev")
    entry = data.get("entry_signature")
    if not isinstance(entry, str) or _HEX64_RE.fullmatch(entry) is None:
        raise LearningValidationError("entry_signature must be lowercase sha256")
    cleaned["entry_signature"] = entry
    ordered = _check_str_list(data.get("ordered_op_ids"), label="ordered_op_ids")
    anchors = _check_str_list(data.get("semantic_anchor_ids"), label="semantic_anchor_ids")
    if len(ordered) != len(anchors):
        raise LearningValidationError("ordered_op_ids and semantic_anchor_ids must align")
    cleaned["ordered_op_ids"] = ordered
    cleaned["semantic_anchor_ids"] = anchors
    slot_names = _check_str_list(
        data.get("slot_names"), label="slot_names", max_items=48, allow_empty=True
    )
    slot_types_raw = data.get("slot_types")
    if not isinstance(slot_types_raw, (list, tuple)):
        raise LearningValidationError("slot_types must be a list")
    slot_types = [_check_slot_type(item) for item in slot_types_raw]
    if len(slot_types) != len(slot_names):
        raise LearningValidationError("slot_names and slot_types must align")
    cleaned["slot_names"] = slot_names
    cleaned["slot_types"] = slot_types
    cleaned["check_ids"] = _check_str_list(data.get("check_ids"), label="check_ids", unique=True)
    transitions_raw = data.get("transition_keys")
    if not isinstance(transitions_raw, (list, tuple)):
        raise LearningValidationError("transition_keys must be a list")
    transitions: list[str] = []
    if len(transitions_raw) > 12:
        raise LearningValidationError("transition_keys exceeds 12 entries")
    for item in transitions_raw:
        if (
            not isinstance(item, str)
            or "\x00" in item
            or _SAFE_TRANSITION_RE.fullmatch(item) is None
        ):
            raise LearningValidationError("transition_keys must be safe transition tokens")
        transitions.append(item)
    if len(set(transitions)) != len(transitions):
        raise LearningValidationError("transition_keys entries must be unique")
    cleaned["transition_keys"] = transitions
    if require_trace_id:
        cleaned["trace_id"] = _check_safe_token(data.get("trace_id"), label="trace_id")
    return cleaned


class TraceRecord(_WireModelBase):
    """Exact value-free trace record persisted outside the active registry."""

    scope_hash: str
    family: str
    profile_rev: str
    entry_signature: str
    ordered_op_ids: list[str]
    semantic_anchor_ids: list[str]
    slot_names: list[str]
    slot_types: list[Literal["text", "int", "bool", "resource"]]
    check_ids: list[str]
    transition_keys: list[str]
    trace_id: str

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.model_dump(mode="json"))


def parse_trace_record(payload: str | bytes | bytearray) -> TraceRecord:
    """Strictly parse one stored trace; duplicate keys/extra fields/NUL refuse."""
    try:
        raw = parse_strict_json(payload, label="trace")
        if not isinstance(raw, dict):
            raise LearningIntegrityError("trace must be a JSON object")
        cleaned = _validate_trace_parts(raw)
        return TraceRecord.model_validate(cleaned)
    except LearningIntegrityError:
        raise
    except (LearningValidationError, ValidationError, LearningError) as exc:
        raise LearningIntegrityError("stored trace failed strict schema validation") from exc
    except Exception as exc:
        raise LearningIntegrityError("stored trace failed strict validation") from exc


def derive_trace_id(source_task_id: str, parts_without_trace_id: Mapping[str, Any]) -> str:
    material = {"source_task_id": source_task_id, **dict(parts_without_trace_id)}
    return hashlib.sha256(
        b"deskagent.learning.trace.v1\x00" + canonical_json_bytes(material)
    ).hexdigest()


@dataclass(frozen=True)
class VerifiedRunEvent:
    """In-memory verified controller event before ordinary redacted logging.

    Rich verification flags are validated locally; only the allowlisted trace
    fields are persisted.  A rejected event is never stored.
    """

    scope_hash: str
    family: str
    profile_rev: str
    entry_signature: str
    ordered_op_ids: tuple[str, ...]
    semantic_anchor_ids: tuple[str, ...]
    slot_names: tuple[str, ...]
    slot_types: tuple[str, ...]
    check_ids: tuple[str, ...]
    transition_keys: tuple[str, ...]
    source_task_id: str
    source_ref: str | None = None
    effects: tuple[str, ...] = ()
    failed_checks: tuple[str, ...] = ()
    human_correction: bool = False
    tainted_controls: tuple[str, ...] = ()
    evaluation_tags: tuple[str, ...] = ()
    dataset_split: str = "dev"
    cost_micro_usd: int = 0
    duration_ns: int = 0
    extra: tuple[str, ...] = ()

    def to_mapping(self) -> dict[str, Any]:
        return {
            "scope_hash": self.scope_hash,
            "family": self.family,
            "profile_rev": self.profile_rev,
            "entry_signature": self.entry_signature,
            "ordered_op_ids": list(self.ordered_op_ids),
            "semantic_anchor_ids": list(self.semantic_anchor_ids),
            "slot_names": list(self.slot_names),
            "slot_types": list(self.slot_types),
            "check_ids": list(self.check_ids),
            "transition_keys": list(self.transition_keys),
            "source_task_id": self.source_task_id,
            "source_ref": self.source_ref,
            "effects": list(self.effects),
            "failed_checks": list(self.failed_checks),
            "human_correction": self.human_correction,
            "tainted_controls": list(self.tainted_controls),
            "evaluation_tags": list(self.evaluation_tags),
            "dataset_split": self.dataset_split,
            "cost_micro_usd": self.cost_micro_usd,
            "duration_ns": self.duration_ns,
        }


_EVENT_FIELDS = frozenset(
    {
        "scope_hash",
        "family",
        "profile_rev",
        "entry_signature",
        "ordered_op_ids",
        "semantic_anchor_ids",
        "slot_names",
        "slot_types",
        "check_ids",
        "transition_keys",
        "source_task_id",
        "source_ref",
        "effects",
        "failed_checks",
        "human_correction",
        "tainted_controls",
        "evaluation_tags",
        "dataset_split",
        "cost_micro_usd",
        "duration_ns",
    }
)


def _is_typed_verified_event(value: object) -> bool:
    return type(value) is VerifiedRunEvent


def parse_event(payload: object) -> VerifiedRunEvent:
    if not _is_typed_verified_event(payload):
        raise LearningValidationError("verified event must be a typed controller VerifiedRunEvent")
    return cast(VerifiedRunEvent, payload)


@dataclass(frozen=True)
class ValidatedEvent:
    record_without_trace: dict[str, Any]
    source_task_id: str
    source_ref: str | None
    cost_micro_usd: int
    duration_ns: int
    effects: tuple[str, ...]


def validate_event(event: VerifiedRunEvent) -> ValidatedEvent:
    """Admit only complete, value-free, non-tainted development traces."""
    raw = event.to_mapping()
    _reject_extra_fields(raw, _EVENT_FIELDS, label="verified event")
    if event.failed_checks:
        raise LearningValidationError("event contains failed checks")
    if event.human_correction is not False:
        raise LearningValidationError("human corrections during execution are rejected")
    if event.tainted_controls:
        raise LearningValidationError("tainted control parameters are rejected")
    if event.evaluation_tags:
        for tag in event.evaluation_tags:
            if not isinstance(tag, str):
                raise LearningValidationError("evaluation tags must be strings")
            lowered = tag.strip().lower()
            if lowered in _EVAL_TAG_TOKENS or any(
                token in lowered for token in ("eval", "holdout", "adversarial")
            ):
                raise LearningValidationError("evaluation tags are rejected")
        raise LearningValidationError("evaluation tags are rejected")
    split = event.dataset_split.strip().lower()
    if split != "dev" and split != "development":
        raise LearningValidationError("only development demonstrations may be captured")
    source_task_id = _check_safe_token(event.source_task_id, label="source_task_id")
    source_ref = event.source_ref
    if source_ref is not None:
        source_ref = _check_safe_token(source_ref, label="source_ref")
    effects = tuple(event.effects)
    if not effects or len(effects) != len(event.ordered_op_ids):
        raise LearningValidationError("effects must explicitly align with operations")
    for effect in effects:
        if not isinstance(effect, str) or effect not in _EFFECTS:
            raise LearningValidationError("event contains an unknown effect")
    record_parts = {
        "scope_hash": event.scope_hash,
        "family": event.family,
        "profile_rev": event.profile_rev,
        "entry_signature": event.entry_signature,
        "ordered_op_ids": list(event.ordered_op_ids),
        "semantic_anchor_ids": list(event.semantic_anchor_ids),
        "slot_names": list(event.slot_names),
        "slot_types": list(event.slot_types),
        "check_ids": list(event.check_ids),
        "transition_keys": list(event.transition_keys),
    }
    try:
        cleaned = _validate_trace_parts(record_parts, require_trace_id=False)
    except LearningValidationError:
        raise
    except Exception as exc:
        raise LearningValidationError("verified event failed trace validation") from exc
    if not cleaned["ordered_op_ids"]:
        raise LearningValidationError("verified event requires at least one operation")
    for slot_type in cleaned["slot_types"]:
        if slot_type not in _SLOT_TYPES:
            raise LearningValidationError("secret slot references are not capture inputs")
    return ValidatedEvent(
        record_without_trace=cleaned,
        source_task_id=source_task_id,
        source_ref=source_ref,
        cost_micro_usd=event.cost_micro_usd,
        duration_ns=event.duration_ns,
        effects=effects,
    )


def capture_entry_signature(observation: Observation) -> str:
    """Stable cross-session hash of lane and semantic controls (no values)."""
    nodes = sorted(
        {
            (
                str(node.role),
                str(node.label),
                tuple(sorted(str(action) for action in node.actions)),
            )
            for node in observation.nodes
        }
    )
    payload = {
        "lane": observation.lane.value,
        "nodes": [list(item) for item in nodes],
    }
    return hashlib.sha256(
        b"deskagent.learning.entry.v1\x00" + canonical_json_bytes(payload)
    ).hexdigest()


def _slot_type_for_kind(kind: SlotKind) -> str | None:
    mapping = {
        SlotKind.TEXT: "text",
        SlotKind.INT: "int",
        SlotKind.BOOL: "bool",
        SlotKind.RESOURCE: "resource",
    }
    return mapping.get(kind)


def _find_map_anchor(
    maps: Sequence[MapDocument], *, op: StepOp, node: Any | None, target: str
) -> tuple[str, MapDocument | None]:
    candidates: list[tuple[str, MapDocument]] = []
    for map_doc in maps:
        for screen in map_doc.screens:
            for anchor in screen.anchors:
                if op.value == "invoke":
                    if anchor.operation == target:
                        candidates.append((anchor.id, map_doc))
                elif (
                    node is not None
                    and anchor.operation is None
                    and anchor.role == node.role
                    and anchor.name == node.label
                ):
                    candidates.append((anchor.id, map_doc))
    if len(candidates) == 1:
        return candidates[0][0], candidates[0][1]
    if candidates:
        # Prefer the first map deterministically if several reviewed maps share
        # the exact same anchor id; otherwise mark unresolved.
        ids = {item[0] for item in candidates}
        if len(ids) == 1:
            return candidates[0][0], candidates[0][1]
    hint = hashlib.sha256(
        f"{op.value}\x00{target}\x00{getattr(node, 'role', '')}\x00{getattr(node, 'label', '')}".encode()
    ).hexdigest()[:24]
    return f"unmapped-{hint}", None


def _map_transition_keys(map_doc: MapDocument | None, anchor_id: str) -> tuple[str, ...]:
    if map_doc is None or anchor_id.startswith("unmapped-"):
        return ()
    keys: list[str] = []
    for screen in map_doc.screens:
        for transition in screen.allowed_transitions:
            if transition.via == anchor_id:
                keys.append(
                    f"{screen.id}->{transition.to}:{transition.via}:{transition.destination or ''}"
                )
    return tuple(dict.fromkeys(keys))


@dataclass(frozen=True)
class CaptureStep:
    op: str
    semantic_anchor_id: str
    slot_names: tuple[str, ...]
    slot_types: tuple[str, ...]
    transition_keys: tuple[str, ...]
    effect: str
    tainted_controls: tuple[str, ...] = ()


def build_capture_step(
    step: Step,
    observation: Observation,
    task: Task,
    maps: Sequence[MapDocument],
    *,
    effect: str,
    slot_order: Sequence[str] | None = None,
) -> CaptureStep:
    """Reduce one executed step to safe semantic metadata (no values)."""
    node: Any | None = None
    target = str(step.target)
    if step.op.value != "invoke":
        node = next((item for item in observation.nodes if item.ref == target), None)
        if node is None:
            node = next((item for item in observation.nodes if item.label == target), None)
    anchor_id, map_doc = _find_map_anchor(maps, op=step.op, node=node, target=target)
    slot_names: list[str] = []
    slot_types: list[str] = []
    tainted: list[str] = []
    args = list(step.args)
    if slot_order is not None:
        args = sorted(
            args,
            key=lambda arg: slot_order.index(arg.name) if arg.name in slot_order else 9999,
        )
    for arg in args:
        slot = task.slots.get(arg.slot)
        if slot is None:
            tainted.append(arg.name)
            continue
        slot_type = _slot_type_for_kind(slot.kind)
        if slot_type is None:
            tainted.append(arg.name)
            continue
        if slot.origin == SlotOrigin.UNTRUSTED and (
            arg.name.lower() in _DESTINATION_ARG_NAMES or step.op.value == "invoke"
        ):
            tainted.append(arg.name)
        slot_names.append(arg.slot)
        slot_types.append(slot_type)
    safe_effect = str(effect)
    return CaptureStep(
        op=step.op.value,
        semantic_anchor_id=anchor_id,
        slot_names=tuple(slot_names),
        slot_types=tuple(slot_types),
        transition_keys=_map_transition_keys(map_doc, anchor_id),
        effect=safe_effect,
        tainted_controls=tuple(sorted(set(tainted))),
    )


@dataclass(frozen=True)
class TraceAdmission:
    accepted: bool
    trace_id: str | None = None
    duplicate: bool = False
    rejected_reason: str | None = None
    stored: bool = False


@dataclass(frozen=True)
class CaptureIndicator:
    active: bool
    profile: str | None
    scope_hash: str | None
    session_id: str | None
    changed_ns: int

    def text(self) -> str:
        if self.active:
            return (
                "CAPTURE ON "
                f"profile={self.profile or '-'} scope={self.scope_hash or '-'} "
                f"session={self.session_id or '-'}"
            )
        return "CAPTURE OFF"


class CaptureStatus:
    OFF = "off"
    ACTIVE = "active"
    WITHDRAWN = "withdrawn"
    CLOSED = "closed"


_APPROVAL_SENTINEL = object()


class CaptureConsent:
    """Typed per-session consent minted by a trusted local operator channel."""

    __slots__ = ("_channel", "_issued_utc", "_profile", "_scope_hash", "_session_id", "_token")
    _profile: str
    _scope_hash: str
    _session_id: str
    _channel: str
    _issued_utc: str

    def __init__(
        self,
        *,
        _mint: object | None = None,
        profile: str = "",
        scope_hash_value: str = "",
        channel: str = "",
        issued_utc: str = "",
    ) -> None:
        if _mint is not _APPROVAL_SENTINEL:
            raise LearningPermissionError(
                "consent must be issued by an explicitly trusted local operator channel"
            )
        if not isinstance(profile, str) or not profile.strip() or len(profile) > 128:
            raise LearningPermissionError("capture consent requires a profile name")
        if not isinstance(scope_hash_value, str) or _HEX64_RE.fullmatch(scope_hash_value) is None:
            raise LearningPermissionError("capture consent requires a concrete scope hash")
        if not isinstance(channel, str) or not channel.strip():
            raise LearningPermissionError("capture consent requires a trusted channel")
        object.__setattr__(self, "_token", uuid.uuid4().hex)
        object.__setattr__(self, "_profile", profile)
        object.__setattr__(self, "_scope_hash", scope_hash_value)
        object.__setattr__(self, "_session_id", uuid.uuid4().hex)
        object.__setattr__(self, "_channel", channel)
        object.__setattr__(self, "_issued_utc", issued_utc)

    @property
    def profile(self) -> str:
        return str(object.__getattribute__(self, "_profile"))

    @property
    def scope_hash(self) -> str:
        return str(object.__getattribute__(self, "_scope_hash"))

    @property
    def session_id(self) -> str:
        return str(object.__getattribute__(self, "_session_id"))

    @property
    def channel(self) -> str:
        return str(object.__getattribute__(self, "_channel"))

    @property
    def issued_utc(self) -> str:
        return str(object.__getattribute__(self, "_issued_utc"))

    def __setattr__(self, name: str, value: Any) -> None:
        del name, value
        raise TypeError("CaptureConsent is immutable")

    def __reduce__(self) -> Any:
        raise TypeError("CaptureConsent cannot be serialized")

    def __copy__(self) -> CaptureConsent:
        raise TypeError("CaptureConsent cannot be copied")

    def __deepcopy__(self, memo: object) -> CaptureConsent:
        del memo
        raise TypeError("CaptureConsent cannot be copied")


def mint_capture_consent(
    *,
    profile: str,
    scope: Scope,
    channel: str,
    now_utc: datetime | str | None = None,
) -> CaptureConsent:
    """Issue per-session consent for a trusted operator channel implementation."""
    if not isinstance(scope, Scope):
        raise LearningPermissionError("capture consent requires a validated Scope")
    if not isinstance(channel, str) or not channel.strip():
        raise LearningPermissionError("capture consent requires a trusted channel")
    if isinstance(now_utc, str):
        issued = format_rfc3339_utc(parse_rfc3339_utc(now_utc))
    elif isinstance(now_utc, datetime):
        issued = format_rfc3339_utc(_now_utc(lambda: now_utc))
    else:
        issued = format_rfc3339_utc(_now_utc(None))
    return CaptureConsent(
        _mint=_APPROVAL_SENTINEL,
        profile=profile,
        scope_hash_value=scope_hash(scope),
        channel=channel.strip(),
        issued_utc=issued,
    )


# ---------------------------------------------------------------------------
# Private store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StoredTrace:
    record: TraceRecord
    session_id: str
    source_task_id: str
    source_ref: str | None
    created_utc: str
    expires_utc: str
    dataset: str


@dataclass(frozen=True)
class ProposalSummary:
    digest: str
    scope_hash: str
    app: str
    name: str
    version: int
    status: str
    bundle_digest: str
    review_digest: str
    created_utc: str
    updated_utc: str


@dataclass(frozen=True)
class AffectedBundle:
    app: str
    name: str
    digest: str
    scope_hash: str


@dataclass(frozen=True)
class DeletedSourceReport:
    source_task_id: str
    trace_ids: tuple[str, ...]
    affected_bundles: tuple[AffectedBundle, ...]


@dataclass(frozen=True)
class WithdrawReport:
    session_id: str
    trace_ids: tuple[str, ...]
    affected_bundles: tuple[AffectedBundle, ...]
    status: str = CaptureStatus.WITHDRAWN

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "trace_ids": list(self.trace_ids),
            "affected_bundles": [
                {
                    "app": item.app,
                    "name": item.name,
                    "digest": item.digest,
                    "scope_hash": item.scope_hash,
                }
                for item in self.affected_bundles
            ],
            "status": self.status,
        }


def withdraw_report_to_dict(report: WithdrawReport) -> dict[str, Any]:
    return report.to_dict()


def _check_secure_tree(path: Path, *, directory: bool) -> None:
    try:
        _require_secure_stat(path, directory=directory)
    except Exception as exc:
        raise LearningStorageError("private learning store failed permission verification") from exc


class LearningStore:
    """Owner-only SQLite + canonical JSON demonstration/review store."""

    def __init__(
        self,
        root: str | Path | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        allowed_roots: Sequence[str | Path] = (),
    ) -> None:
        self.root = Path(root) if root is not None else default_learning_root()
        self.root = self.root.expanduser()
        if not self.root.is_absolute():
            self.root = self.root.absolute()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._closed = False
        if self.root.is_symlink():
            raise LearningStorageError("learning store root must not be a symlink")
        root_guards = tuple(Path(item) for item in allowed_roots)
        try:
            _make_secure_directory(self.root, allowed_roots=root_guards)
        except LearningError:
            raise
        except Exception as exc:
            raise LearningStorageError("unable to create private learning root") from exc
        _check_secure_tree(self.root, directory=True)
        self.traces_dir = self.root / "traces"
        self.proposals_dir = self.root / "proposals"
        self.replays_dir = self.root / "replays"
        for directory in (self.traces_dir, self.proposals_dir, self.replays_dir):
            if directory.is_symlink():
                raise LearningStorageError("learning subdirectory must not be a symlink")
            try:
                _make_secure_directory(directory, allowed_roots=root_guards)
            except Exception as exc:
                raise LearningStorageError("unable to create private learning directory") from exc
            _check_secure_tree(directory, directory=True)
        self.db_path = self.root / "learning.sqlite3"
        if self.db_path.is_symlink():
            raise LearningStorageError("learning database must not be a symlink")
        try:
            _ensure_secure_file(self.db_path)
        except Exception as exc:
            raise LearningStorageError("unable to create private learning database") from exc
        try:
            self._connection = sqlite3.connect(
                str(self.db_path),
                timeout=1.0,
                isolation_level=None,
                check_same_thread=False,
            )
        except sqlite3.Error as exc:
            raise LearningStorageError("unable to open learning database") from exc
        self._connection.row_factory = sqlite3.Row
        try:
            self._configure()
            self._migrate()
            self._secure_sidecars()
            self.purge_expired()
        except BaseException:
            with contextlib.suppress(Exception):
                self._connection.close()
            self._closed = True
            raise

    @property
    def closed(self) -> bool:
        return self._closed

    def _require_open(self) -> None:
        if self._closed:
            raise LearningStorageError("learning store is closed")

    def _now(self) -> datetime:
        return _now_utc(self._clock)

    def _now_text(self) -> str:
        return format_rfc3339_utc(self._now())

    def _configure(self) -> None:
        try:
            self._connection.execute("PRAGMA busy_timeout = 1000")
            self._connection.execute("PRAGMA foreign_keys = ON")
            row = self._connection.execute("PRAGMA journal_mode = WAL").fetchone()
            if row is None or str(row[0]).lower() != "wal":
                raise LearningStorageError("unable to enable WAL mode on learning store")
            self._connection.execute("PRAGMA synchronous = FULL")
            self._connection.execute("PRAGMA temp_store = MEMORY")
            self._connection.execute("PRAGMA secure_delete = ON")
        except sqlite3.Error as exc:
            raise LearningStorageError("learning database configuration failed") from exc

    def _secure_sidecars(self) -> None:
        base = self.db_path.name
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = self.root / f"{base}{suffix}"
            if not os.path.lexists(path):
                continue
            if path.is_symlink():
                raise LearningStorageError("learning database sidecar must not be a symlink")
            if suffix:
                try:
                    os.chmod(path, FILE_MODE)
                except OSError as exc:
                    raise LearningStorageError("unable to secure learning sidecar") from exc
            _check_secure_tree(path, directory=False)

    def _create_v2_tables(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS traces (
                trace_id TEXT PRIMARY KEY,
                scope_hash TEXT NOT NULL,
                session_id TEXT NOT NULL,
                source_task_id TEXT NOT NULL,
                source_ref TEXT,
                created_utc TEXT NOT NULL,
                expires_utc TEXT NOT NULL,
                family TEXT NOT NULL,
                profile_rev TEXT NOT NULL,
                dataset TEXT NOT NULL DEFAULT 'dev' CHECK(dataset = 'dev')
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_traces_scope ON traces(scope_hash, family)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_traces_source ON traces(source_task_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_traces_session ON traces(session_id)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS consents (
                session_id TEXT PRIMARY KEY,
                profile TEXT NOT NULL,
                scope_hash TEXT NOT NULL,
                granted_utc TEXT NOT NULL,
                withdrawn_utc TEXT,
                status TEXT NOT NULL CHECK(status IN ('active','withdrawn','closed'))
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS deleted_sources (
                source_task_id TEXT PRIMARY KEY,
                deleted_utc TEXT NOT NULL,
                reason TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS costs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL CHECK(kind IN ('capture','validation','review')),
                scope_hash TEXT NOT NULL,
                ref TEXT,
                cost_micro_usd INTEGER NOT NULL DEFAULT 0 CHECK(cost_micro_usd >= 0),
                duration_ns INTEGER NOT NULL DEFAULT 0 CHECK(duration_ns >= 0),
                created_utc TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS proposals (
                digest TEXT PRIMARY KEY,
                scope_hash TEXT NOT NULL,
                app TEXT NOT NULL,
                name TEXT NOT NULL,
                version INTEGER NOT NULL,
                status TEXT NOT NULL,
                bundle_digest TEXT NOT NULL,
                review_digest TEXT NOT NULL,
                created_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS learned_bundles (
                name TEXT NOT NULL,
                app TEXT NOT NULL,
                scope_hash TEXT NOT NULL,
                digest TEXT NOT NULL,
                proposal_digest TEXT NOT NULL,
                review_digest TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN
                    ('ACTIVE','SUPERSEDED','DISABLED_PENDING_REVIEW','REVOKED','ROLLED_BACK')),
                review_ref TEXT NOT NULL,
                trace_ids_json TEXT NOT NULL,
                source_task_ids_json TEXT NOT NULL,
                created_utc TEXT NOT NULL,
                updated_utc TEXT NOT NULL,
                PRIMARY KEY(scope_hash, app, name, digest)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_learned_scope_name "
            "ON learned_bundles(scope_hash, app, name)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS revocations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_hash TEXT NOT NULL,
                app TEXT NOT NULL,
                name TEXT NOT NULL,
                digest TEXT NOT NULL,
                reason TEXT NOT NULL,
                created_utc TEXT NOT NULL,
                reconciled_utc TEXT,
                reconciled_by TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL,
                scope_hash TEXT,
                ref TEXT,
                reason TEXT,
                created_utc TEXT NOT NULL
            )
            """
        )

    def _migrate(self) -> None:
        with self._lock:
            try:
                row = self._connection.execute("PRAGMA user_version").fetchone()
                version = int(row[0]) if row is not None else 0
                if version > STORE_SCHEMA_VERSION:
                    raise LearningIntegrityError("learning store schema is newer than supported")
                if version == 0:
                    self._connection.execute("BEGIN IMMEDIATE")
                    try:
                        self._create_v2_tables(self._connection)
                        self._connection.execute(f"PRAGMA user_version = {STORE_SCHEMA_VERSION}")
                        self._connection.execute("COMMIT")
                    except BaseException:
                        if self._connection.in_transaction:
                            self._connection.execute("ROLLBACK")
                        raise
                elif version == 1:
                    # v1 stored only the original trace metadata without
                    # source_ref/dataset and had no learned bundle/revocation tables.
                    self._connection.execute("BEGIN IMMEDIATE")
                    try:
                        self._create_v2_tables(self._connection)
                        columns = {
                            str(info["name"])
                            for info in self._connection.execute(
                                "PRAGMA table_info(traces)"
                            ).fetchall()
                        }
                        if "source_ref" not in columns:
                            self._connection.execute(
                                "ALTER TABLE traces ADD COLUMN source_ref TEXT"
                            )
                        if "dataset" not in columns:
                            self._connection.execute(
                                "ALTER TABLE traces ADD COLUMN dataset TEXT NOT NULL DEFAULT 'dev'"
                            )
                        self._connection.execute(f"PRAGMA user_version = {STORE_SCHEMA_VERSION}")
                        self._connection.execute("COMMIT")
                    except BaseException:
                        if self._connection.in_transaction:
                            self._connection.execute("ROLLBACK")
                        raise
                self._verify_schema()
            except LearningError:
                raise
            except sqlite3.Error as exc:
                raise LearningStorageError("unable to migrate learning store") from exc

    def _verify_schema(self) -> None:
        required_traces = {
            "trace_id",
            "scope_hash",
            "session_id",
            "source_task_id",
            "source_ref",
            "created_utc",
            "expires_utc",
            "family",
            "profile_rev",
            "dataset",
        }
        columns = {
            str(info["name"])
            for info in self._connection.execute("PRAGMA table_info(traces)").fetchall()
        }
        if not required_traces.issubset(columns):
            raise LearningIntegrityError("learning traces table schema differs from v2")
        rows = self._connection.execute("PRAGMA foreign_key_check").fetchall()
        if rows:
            raise LearningIntegrityError("learning store integrity check failed")

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._require_open()
        with self._lock:
            _check_secure_tree(self.root, directory=True)
            _check_secure_tree(self.db_path, directory=False)
            self._secure_sidecars()
            try:
                self._connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise LearningStorageError("learning store is busy or unavailable") from exc
            try:
                yield self._connection
            except BaseException:
                if self._connection.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        self._connection.execute("ROLLBACK")
                raise
            try:
                self._connection.execute("COMMIT")
            except BaseException:
                if self._connection.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        self._connection.execute("ROLLBACK")
                raise

    def _audit(
        self,
        conn: sqlite3.Connection,
        kind: str,
        *,
        scope_value: str | None = None,
        ref: str | None = None,
        reason: str | None = None,
        now_text: str,
    ) -> None:
        conn.execute(
            "INSERT INTO audit(kind, scope_hash, ref, reason, created_utc) VALUES(?,?,?,?,?)",
            (kind[:64], scope_value, ref, reason, now_text),
        )

    # -- canonical private files -------------------------------------------

    def _trace_path(self, trace_id: str) -> Path:
        if not isinstance(trace_id, str) or _HEX64_RE.fullmatch(trace_id) is None:
            raise LearningValidationError("trace id must be lowercase sha256")
        return self.traces_dir / f"{trace_id}.json"

    def _proposal_path(self, digest: str) -> Path:
        if not isinstance(digest, str) or _HEX64_RE.fullmatch(digest) is None:
            raise LearningValidationError("proposal digest must be lowercase sha256")
        return self.proposals_dir / f"{digest}.json"

    def _replay_path(self, digest: str) -> Path:
        if not isinstance(digest, str) or _HEX64_RE.fullmatch(digest) is None:
            raise LearningValidationError("replay digest must be lowercase sha256")
        return self.replays_dir / f"{digest}.json"

    def _write_immutable(self, path: Path, payload: bytes) -> None:
        if path.is_symlink():
            raise LearningStorageError("private learning file must not be a symlink")
        parent = path.parent
        _check_secure_tree(parent, directory=True)
        if os.path.lexists(path):
            existing = self._read_secure_file(path, max_bytes=512 * 1024)
            if existing != payload:
                raise LearningIntegrityError("immutable private file content differs")
            return
        temp = parent / f".tmp-{uuid.uuid4().hex}"
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE)
        try:
            try:
                os.write(fd, payload)
                os.fsync(fd)
                os.fchmod(fd, FILE_MODE)
            finally:
                os.close(fd)
            try:
                os.link(temp, path)
            except FileExistsError:
                existing = self._read_secure_file(path, max_bytes=512 * 1024)
                if existing != payload:
                    raise LearningIntegrityError("immutable private file content differs") from None
            dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            with contextlib.suppress(OSError):
                if temp.exists():
                    temp.unlink()

    def _write_replace(self, path: Path, payload: bytes) -> None:
        if path.is_symlink():
            raise LearningStorageError("private learning file must not be a symlink")
        parent = path.parent
        _check_secure_tree(parent, directory=True)
        temp = parent / f".tmp-{uuid.uuid4().hex}"
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE)
        try:
            try:
                os.write(fd, payload)
                os.fsync(fd)
                os.fchmod(fd, FILE_MODE)
            finally:
                os.close(fd)
            os.replace(temp, path)
            dir_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            with contextlib.suppress(OSError):
                if temp.exists():
                    temp.unlink()

    def _read_secure_file(self, path: Path, *, max_bytes: int = 512 * 1024) -> bytes:
        if path.is_symlink():
            raise LearningIntegrityError("private learning file must not be a symlink")
        _check_secure_tree(path, directory=False)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise LearningIntegrityError("unable to read private learning file") from exc
        if len(raw) > max_bytes:
            raise LearningIntegrityError("private learning file exceeds size limit")
        return raw

    def _read_canonical_json(self, path: Path, *, label: str) -> Any:
        raw = self._read_secure_file(path)
        parsed = parse_strict_json(raw, label=label)
        if not isinstance(parsed, dict):
            raise LearningIntegrityError(f"{label} must be a JSON object")
        if canonical_json_bytes(parsed) != raw:
            raise LearningIntegrityError(f"{label} is not canonical UTF-8 JSON")
        return parsed

    # -- consent lifecycle -------------------------------------------------

    def record_consent(
        self, session_id: str, *, profile: str, scope_value: str, granted_utc: str
    ) -> None:
        self._require_open()
        _check_safe_token(session_id, label="session_id")
        _check_safe_token(profile, label="profile")
        if _HEX64_RE.fullmatch(scope_value) is None:
            raise LearningValidationError("consent requires a concrete scope hash")
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO consents(session_id, profile, scope_hash, granted_utc, status) "
                "VALUES(?,?,?,?, 'active')",
                (session_id, profile, scope_value, granted_utc),
            )
            self._audit(
                conn,
                "capture_consent_granted",
                scope_value=scope_value,
                ref=session_id,
                now_text=granted_utc,
            )

    def close_consent(self, session_id: str) -> None:
        self._require_open()
        with self._transaction() as conn:
            conn.execute(
                "UPDATE consents SET status = 'closed', withdrawn_utc = ? "
                "WHERE session_id = ? AND status = 'active'",
                (self._now_text(), session_id),
            )
            self._audit(conn, "capture_session_closed", ref=session_id, now_text=self._now_text())

    def consent_active(self, session_id: str, *, scope_value: str) -> bool:
        self._require_open()
        with self._lock:
            row = self._connection.execute(
                "SELECT scope_hash, status FROM consents WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return (
            row is not None
            and str(row["status"]) == "active"
            and str(row["scope_hash"]) == scope_value
        )

    def withdraw_session(
        self,
        session_id: str,
        *,
        reason: str = "consent_withdrawn",
        now_utc: datetime | None = None,
        registry: Any | None = None,
        scope: Scope | None = None,
        operator: Any | None = None,
    ) -> WithdrawReport:
        """Immediately purge every trace captured under one consent session.

        When ``scope`` is supplied (production operator path) the consent,
        traces, proposals and affected bundles must all belong to that exact
        scope; a session from another account/scope is rejected before any
        rows or files are modified.
        """
        self._require_open()
        from .promote import _promotion_lock

        scope_value = scope_hash(scope) if scope is not None else None
        with _promotion_lock(self.root):
            now = _now_utc(lambda: now_utc) if now_utc is not None else self._now()
            now_text = format_rfc3339_utc(now)
            safe_reason = _check_safe_token(reason, label="reason")
            trace_ids: list[str] = []
            affected: list[AffectedBundle] = []
            invalidated: list[str] = []
            with self._transaction() as conn:
                consent_row = conn.execute(
                    "SELECT scope_hash, status FROM consents WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                if scope_value is not None:
                    if consent_row is None:
                        raise LearningNotFoundError("capture session does not exist")
                    if str(consent_row["scope_hash"]) != scope_value:
                        raise LearningPermissionError(
                            "capture session belongs to another scope/account"
                        )
                if scope_value is not None:
                    rows = conn.execute(
                        "SELECT trace_id, source_task_id FROM traces "
                        "WHERE session_id = ? AND scope_hash = ?",
                        (session_id, scope_value),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT trace_id, source_task_id FROM traces WHERE session_id = ?",
                        (session_id,),
                    ).fetchall()
                trace_ids = [str(row["trace_id"]) for row in rows]
                source_ids = sorted({str(row["source_task_id"]) for row in rows})
                if scope_value is not None:
                    conn.execute(
                        "DELETE FROM traces WHERE session_id = ? AND scope_hash = ?",
                        (session_id, scope_value),
                    )
                    conn.execute(
                        "UPDATE consents SET status = 'withdrawn', withdrawn_utc = ? "
                        "WHERE session_id = ? AND scope_hash = ?",
                        (now_text, session_id, scope_value),
                    )
                else:
                    conn.execute("DELETE FROM traces WHERE session_id = ?", (session_id,))
                    conn.execute(
                        "UPDATE consents SET status = 'withdrawn', withdrawn_utc = ? WHERE session_id = ?",
                        (now_text, session_id),
                    )
                if trace_ids:
                    affected = self._mark_affected_bundles(
                        conn, trace_ids, source_ids, now_text, scope_value=scope_value
                    )
                    invalidated = self._invalidate_proposals(
                        conn, trace_ids, source_ids, now_text, scope_value=scope_value
                    )
                self._audit(
                    conn,
                    "capture_consent_withdrawn",
                    ref=session_id,
                    reason=safe_reason,
                    now_text=now_text,
                )
                for item in affected:
                    self._audit(
                        conn,
                        "learned_bundle_disabled_pending_review",
                        scope_value=item.scope_hash,
                        ref=item.digest,
                        reason="source_withdrawn_pending_review",
                        now_text=now_text,
                    )
            for trace_id in trace_ids:
                with contextlib.suppress(OSError):
                    self._trace_path(trace_id).unlink()
            for digest in invalidated:
                with contextlib.suppress(OSError):
                    self._replay_path(digest).unlink()
            if affected and registry is not None and scope is not None:
                from .rollback import disable_affected_bundles

                disable_affected_bundles(
                    self,
                    registry,
                    scope,
                    affected,
                    operator=operator,
                    reason="source_withdrawn_pending_review",
                )
            return WithdrawReport(
                session_id=session_id,
                trace_ids=tuple(trace_ids),
                affected_bundles=tuple(affected),
            )

    def delete_source(
        self,
        source_task_id: str,
        *,
        reason: str = "source_deleted",
        now_utc: datetime | None = None,
        registry: Any | None = None,
        scope: Scope | None = None,
        operator: Any | None = None,
    ) -> DeletedSourceReport:
        """Delete source references, detach traces and disable affected bundles."""
        self._require_open()
        from .promote import _promotion_lock

        with _promotion_lock(self.root):
            safe_source = _check_safe_token(source_task_id, label="source_task_id")
            safe_reason = _check_safe_token(reason, label="reason")
            now = _now_utc(lambda: now_utc) if now_utc is not None else self._now()
            now_text = format_rfc3339_utc(now)
            trace_ids: list[str] = []
            affected: list[AffectedBundle] = []
            invalidated: list[str] = []
            with self._transaction() as conn:
                rows = conn.execute(
                    "SELECT trace_id FROM traces WHERE source_task_id = ?",
                    (safe_source,),
                ).fetchall()
                trace_ids = [str(row["trace_id"]) for row in rows]
                conn.execute("DELETE FROM traces WHERE source_task_id = ?", (safe_source,))
                conn.execute(
                    "INSERT INTO deleted_sources(source_task_id, deleted_utc, reason) "
                    "VALUES(?,?,?) ON CONFLICT(source_task_id) DO UPDATE SET "
                    "deleted_utc=excluded.deleted_utc, reason=excluded.reason",
                    (safe_source, now_text, safe_reason),
                )
                affected = self._mark_affected_bundles(conn, trace_ids, [safe_source], now_text)
                invalidated = self._invalidate_proposals(conn, trace_ids, [safe_source], now_text)
                self._audit(
                    conn,
                    "source_deleted",
                    ref=safe_source,
                    reason=safe_reason,
                    now_text=now_text,
                )
                for item in affected:
                    self._audit(
                        conn,
                        "learned_bundle_disabled_pending_review",
                        scope_value=item.scope_hash,
                        ref=item.digest,
                        reason="source_deleted_pending_review",
                        now_text=now_text,
                    )
            for trace_id in trace_ids:
                with contextlib.suppress(OSError):
                    self._trace_path(trace_id).unlink()
            for digest in invalidated:
                with contextlib.suppress(OSError):
                    self._replay_path(digest).unlink()
            if affected and registry is not None and scope is not None:
                from .rollback import disable_affected_bundles

                disable_affected_bundles(
                    self,
                    registry,
                    scope,
                    affected,
                    operator=operator,
                    reason="source_deleted_pending_review",
                )
            return DeletedSourceReport(
                source_task_id=safe_source,
                trace_ids=tuple(trace_ids),
                affected_bundles=tuple(affected),
            )

    def _mark_affected_bundles(
        self,
        conn: sqlite3.Connection,
        trace_ids: Sequence[str],
        source_task_ids: Sequence[str],
        now_text: str,
        *,
        scope_value: str | None = None,
    ) -> list[AffectedBundle]:
        trace_set = set(trace_ids)
        source_set = set(source_task_ids)
        if scope_value is not None:
            rows = conn.execute(
                "SELECT app, name, scope_hash, digest, trace_ids_json, source_task_ids_json, status "
                "FROM learned_bundles WHERE scope_hash = ?",
                (scope_value,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT app, name, scope_hash, digest, trace_ids_json, source_task_ids_json, status "
                "FROM learned_bundles"
            ).fetchall()
        affected: list[AffectedBundle] = []
        for row in rows:
            if scope_value is not None and str(row["scope_hash"]) != scope_value:
                continue
            try:
                bundle_traces = set(json.loads(str(row["trace_ids_json"])))
                bundle_sources = set(json.loads(str(row["source_task_ids_json"])))
            except (ValueError, TypeError):
                continue
            if not ((trace_set & bundle_traces) or (source_set & bundle_sources)):
                continue
            status = str(row["status"])
            remaining_traces = sorted(bundle_traces - trace_set)
            remaining_sources = sorted(bundle_sources - source_set)
            new_status = (
                "DISABLED_PENDING_REVIEW"
                if status in ("ACTIVE", "SUPERSEDED", "ROLLED_BACK")
                else status
            )
            conn.execute(
                "UPDATE learned_bundles SET status = ?, trace_ids_json = ?, "
                "source_task_ids_json = ?, updated_utc = ? "
                "WHERE scope_hash = ? AND app = ? AND name = ? AND digest = ?",
                (
                    new_status,
                    canonical_json_bytes(remaining_traces).decode("utf-8"),
                    canonical_json_bytes(remaining_sources).decode("utf-8"),
                    now_text,
                    str(row["scope_hash"]),
                    str(row["app"]),
                    str(row["name"]),
                    str(row["digest"]),
                ),
            )
            affected.append(
                AffectedBundle(
                    app=str(row["app"]),
                    name=str(row["name"]),
                    digest=str(row["digest"]),
                    scope_hash=str(row["scope_hash"]),
                )
            )
        return affected

    def _invalidate_proposals(
        self,
        conn: sqlite3.Connection,
        removed_trace_ids: Sequence[str],
        removed_source_ids: Sequence[str],
        now_text: str,
        *,
        scope_value: str | None = None,
    ) -> list[str]:
        """Scrub deleted source refs and invalidate dependent drafts/reviews."""
        trace_set = set(removed_trace_ids)
        source_set = set(removed_source_ids)
        if scope_value is not None:
            rows = conn.execute(
                "SELECT digest, status, scope_hash FROM proposals WHERE scope_hash = ?",
                (scope_value,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT digest, status, scope_hash FROM proposals").fetchall()
        invalidated: list[str] = []
        for row in rows:
            if scope_value is not None and str(row["scope_hash"]) != scope_value:
                continue
            digest = str(row["digest"])
            try:
                path = self._proposal_path(digest)
                raw = self._read_secure_file(path, max_bytes=1024 * 1024)
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue
            if scope_value is not None and str(payload.get("scope_hash")) != scope_value:
                continue
            provenance = payload.get("provenance")
            if not isinstance(provenance, dict):
                continue
            trace_ids = provenance.get("trace_ids")
            source_task_ids = provenance.get("source_task_ids")
            if not isinstance(trace_ids, list) or not isinstance(source_task_ids, list):
                continue
            matched = bool(trace_set & {str(item) for item in trace_ids}) or bool(
                source_set & {str(item) for item in source_task_ids}
            )
            if not matched:
                continue
            provenance["trace_ids"] = [
                str(item) for item in trace_ids if str(item) not in trace_set
            ]
            provenance["source_task_ids"] = [
                str(item) for item in source_task_ids if str(item) not in source_set
            ]
            payload["provenance"] = provenance
            _write_canonical = canonical_json_bytes(payload)
            try:
                self._write_replace(path, _write_canonical)
            except LearningError:
                continue
            status = str(row["status"])
            new_status = "DISABLED" if status == "PUBLISHED" else "INVALIDATED"
            conn.execute(
                "UPDATE proposals SET status = ?, updated_utc = ? WHERE digest = ?",
                (new_status, now_text, digest),
            )
            self._audit(
                conn,
                "proposal_invalidated",
                ref=digest,
                reason="source_removed",
                now_text=now_text,
            )
            invalidated.append(digest)
        return invalidated

    # -- trace storage -----------------------------------------------------

    def record_trace(
        self,
        event: VerifiedRunEvent,
        *,
        session_id: str,
        now_utc: datetime | None = None,
    ) -> TraceAdmission:
        self._require_open()
        if not _is_typed_verified_event(event):
            return TraceAdmission(accepted=False, rejected_reason="typed_event_required")
        try:
            parsed_event = parse_event(event)
            validated = validate_event(parsed_event)
        except (LearningValidationError, LearningError) as exc:
            reason = str(exc).split(":", 1)[0].strip() or "invalid_event"
            return TraceAdmission(accepted=False, rejected_reason=reason)
        if not self.consent_active(session_id, scope_value=parsed_event.scope_hash):
            return TraceAdmission(accepted=False, rejected_reason="capture_consent_inactive")
        trace_id = derive_trace_id(validated.source_task_id, validated.record_without_trace)
        parts = {**validated.record_without_trace, "trace_id": trace_id}
        try:
            record = TraceRecord.model_validate(parts)
        except ValidationError:
            return TraceAdmission(accepted=False, rejected_reason="invalid_trace")
        now = _now_utc(lambda: now_utc) if now_utc is not None else self._now()
        expires = now + timedelta(days=CAPTURE_RETENTION_DAYS)
        created_text = format_rfc3339_utc(now)
        expires_text = format_rfc3339_utc(expires)
        payload = record.canonical_bytes()
        path = self._trace_path(trace_id)
        duplicate = False
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM traces WHERE trace_id = ?", (trace_id,)
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["scope_hash"]) != record.scope_hash
                    or str(existing["source_task_id"]) != validated.source_task_id
                    or str(existing["session_id"]) != session_id
                ):
                    raise LearningConflictError("duplicate trace id has different metadata")
                duplicate = True
            else:
                conn.execute(
                    "INSERT INTO traces(trace_id, scope_hash, session_id, source_task_id, "
                    "source_ref, created_utc, expires_utc, family, profile_rev, dataset) "
                    "VALUES(?,?,?,?,?,?,?,?,?, 'dev')",
                    (
                        trace_id,
                        record.scope_hash,
                        session_id,
                        validated.source_task_id,
                        validated.source_ref,
                        created_text,
                        expires_text,
                        record.family,
                        record.profile_rev,
                    ),
                )
                self._audit(
                    conn,
                    "trace_captured",
                    scope_value=record.scope_hash,
                    ref=trace_id,
                    now_text=created_text,
                )
        if not duplicate:
            try:
                self._write_immutable(path, payload)
            except BaseException:
                with self._transaction() as conn:
                    conn.execute("DELETE FROM traces WHERE trace_id = ?", (trace_id,))
                raise
            self.record_cost(
                "capture",
                scope_hash=record.scope_hash,
                cost_micro_usd=validated.cost_micro_usd,
                duration_ns=validated.duration_ns,
                ref=trace_id,
                now_utc=now,
            )
        return TraceAdmission(
            accepted=True,
            trace_id=trace_id,
            duplicate=duplicate,
            stored=not duplicate,
        )

    def _row_to_stored_trace(self, row: sqlite3.Row) -> StoredTrace:
        trace_id = str(row["trace_id"])
        path = self._trace_path(trace_id)
        if not path.is_file():
            raise LearningIntegrityError("stored trace file is missing")
        raw = self._read_secure_file(path)
        try:
            record = parse_trace_record(raw)
        except LearningError:
            raise
        if record.canonical_bytes() != raw:
            raise LearningIntegrityError("stored trace is not canonical UTF-8 JSON")
        if record.trace_id != trace_id:
            raise LearningIntegrityError("stored trace identity differs from index")
        if (
            record.scope_hash != str(row["scope_hash"])
            or record.family != str(row["family"])
            or record.profile_rev != str(row["profile_rev"])
        ):
            raise LearningIntegrityError("stored trace metadata differs from index")
        if str(row["dataset"]) != "dev":
            raise LearningIntegrityError("evaluation traces are not allowed in the store")
        return StoredTrace(
            record=record,
            session_id=str(row["session_id"]),
            source_task_id=str(row["source_task_id"]),
            source_ref=None if row["source_ref"] is None else str(row["source_ref"]),
            created_utc=str(row["created_utc"]),
            expires_utc=str(row["expires_utc"]),
            dataset=str(row["dataset"]),
        )

    def get_trace(self, trace_id: str, *, scope_value: str | None = None) -> StoredTrace:
        self._require_open()
        self.purge_expired()
        with self._lock:
            if scope_value is None:
                row = self._connection.execute(
                    "SELECT * FROM traces WHERE trace_id = ?", (trace_id,)
                ).fetchone()
            else:
                row = self._connection.execute(
                    "SELECT * FROM traces WHERE trace_id = ? AND scope_hash = ?",
                    (trace_id, scope_value),
                ).fetchone()
        if row is None:
            raise LearningNotFoundError("trace is not present in the private store")
        return self._row_to_stored_trace(row)

    def list_traces(
        self,
        *,
        scope_value: str | None = None,
        family: str | None = None,
        include_expired: bool = False,
    ) -> list[StoredTrace]:
        self._require_open()
        if not include_expired:
            self.purge_expired()
        with self._lock:
            clauses: list[str] = []
            params: list[Any] = []
            if scope_value is not None:
                clauses.append("scope_hash = ?")
                params.append(scope_value)
            if family is not None:
                clauses.append("family = ?")
                params.append(family)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = self._connection.execute(
                f"SELECT * FROM traces {where} ORDER BY created_utc, trace_id",
                tuple(params),
            ).fetchall()
        return [self._row_to_stored_trace(row) for row in rows]

    def purge_expired(self, *, now_utc: datetime | None = None) -> int:
        """Remove expired traces, invalidate dependent proposals/replays/reviews."""
        self._require_open()
        from .promote import _promotion_lock

        with _promotion_lock(self.root):
            now = _now_utc(lambda: now_utc) if now_utc is not None else self._now()
            cutoff = format_rfc3339_utc(now)
            expired: list[str] = []
            invalidated: list[str] = []
            with self._transaction() as conn:
                rows = conn.execute(
                    "SELECT trace_id, source_task_id FROM traces WHERE expires_utc <= ?",
                    (cutoff,),
                ).fetchall()
                expired = [str(row["trace_id"]) for row in rows]
                expired_sources = sorted({str(row["source_task_id"]) for row in rows})
                if expired:
                    conn.executemany(
                        "DELETE FROM traces WHERE trace_id = ?", [(item,) for item in expired]
                    )
                    self._mark_affected_bundles(conn, expired, expired_sources, cutoff)
                    invalidated = self._invalidate_proposals(conn, expired, expired_sources, cutoff)
                    self._audit(
                        conn,
                        "traces_expired",
                        ref=f"count:{len(expired)}",
                        now_text=cutoff,
                    )
            for trace_id in expired:
                with contextlib.suppress(OSError):
                    self._trace_path(trace_id).unlink()
            for digest in invalidated:
                with contextlib.suppress(OSError):
                    self._replay_path(digest).unlink()
            return len(expired)

    def verify_live_provenance(
        self,
        *,
        scope_hash: str,
        family: str,
        profile_rev: str,
        entry_signature: str,
        ordered_op_ids: Sequence[str],
        semantic_anchor_ids: Sequence[str],
        slot_names: Sequence[str],
        slot_types: Sequence[str],
        check_ids: Sequence[str],
        transition_keys: Sequence[str],
        source_task_ids: Sequence[str],
        trace_ids: Sequence[str],
        now_utc: datetime | None = None,
    ) -> None:
        """Verify exact distinct live, unexpired, unwithdrawn source bindings."""
        self._require_open()
        now = _now_utc(lambda: now_utc) if now_utc is not None else self._now()
        self.purge_expired(now_utc=now)
        if _HEX64_RE.fullmatch(scope_hash) is None:
            raise LearningBlockedError("source_provenance_invalid_scope")
        sources = list(source_task_ids)
        traces = list(trace_ids)
        if (
            len(sources) != len(set(sources))
            or len(traces) != len(set(traces))
            or len(sources) < 3
            or len(traces) < 3
        ):
            raise LearningBlockedError("source_provenance_insufficient_distinct_sources")
        source_set = set(sources)
        expected_record = {
            "scope_hash": scope_hash,
            "family": family,
            "profile_rev": profile_rev,
            "entry_signature": entry_signature,
            "ordered_op_ids": list(ordered_op_ids),
            "semantic_anchor_ids": list(semantic_anchor_ids),
            "slot_names": list(slot_names),
            "slot_types": list(slot_types),
            "check_ids": list(check_ids),
            "transition_keys": list(transition_keys),
        }
        live_sources: set[str] = set()
        for trace_id in traces:
            with self._lock:
                row = self._connection.execute(
                    "SELECT * FROM traces WHERE trace_id = ?", (trace_id,)
                ).fetchone()
            if row is None:
                raise LearningBlockedError("source_provenance_missing_trace")
            if str(row["scope_hash"]) != scope_hash:
                raise LearningBlockedError("source_provenance_scope_mismatch")
            source_id = str(row["source_task_id"])
            if source_id not in source_set:
                raise LearningBlockedError("source_provenance_source_mismatch")
            if self.deleted_source(source_id):
                raise LearningBlockedError("source_provenance_deleted_source")
            try:
                expires = parse_rfc3339_utc(str(row["expires_utc"]))
            except ValueError as exc:
                raise LearningIntegrityError("stored trace expiry is invalid") from exc
            if now >= expires:
                raise LearningBlockedError("source_provenance_expired_trace")
            with self._lock:
                consent_row = self._connection.execute(
                    "SELECT status FROM consents WHERE session_id = ?",
                    (str(row["session_id"]),),
                ).fetchone()
            if consent_row is None or str(consent_row["status"]) not in ("active", "closed"):
                raise LearningBlockedError("source_provenance_withdrawn_source")
            stored = self._row_to_stored_trace(row)
            dumped = stored.record.model_dump(mode="json")
            for key, expected in expected_record.items():
                if dumped.get(key) != expected:
                    raise LearningBlockedError("source_provenance_trace_mismatch")
            live_sources.add(source_id)
        if live_sources != source_set:
            raise LearningBlockedError("source_provenance_missing_source")

    # -- costs -------------------------------------------------------------

    def record_cost(
        self,
        kind: str,
        *,
        scope_hash: str,
        cost_micro_usd: int = 0,
        duration_ns: int = 0,
        ref: str | None = None,
        now_utc: datetime | None = None,
    ) -> None:
        self._require_open()
        if kind not in ("capture", "validation", "review"):
            raise LearningValidationError("cost kind must be capture, validation or review")
        if type(cost_micro_usd) is not int or cost_micro_usd < 0:
            raise LearningValidationError("cost_micro_usd must be a non-negative integer")
        if type(duration_ns) is not int or duration_ns < 0:
            raise LearningValidationError("duration_ns must be a non-negative integer")
        if _HEX64_RE.fullmatch(scope_hash) is None:
            raise LearningValidationError("cost scope_hash must be lowercase sha256")
        safe_ref = None if ref is None else _check_safe_token(ref, label="cost ref")
        now = _now_utc(lambda: now_utc) if now_utc is not None else self._now()
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO costs(kind, scope_hash, ref, cost_micro_usd, duration_ns, created_utc) "
                "VALUES(?,?,?,?,?,?)",
                (kind, scope_hash, safe_ref, cost_micro_usd, duration_ns, format_rfc3339_utc(now)),
            )

    def cost_summary(
        self, scope_hash: str, *, refs: Sequence[str] | None = None
    ) -> dict[str, dict[str, int]]:
        self._require_open()
        result: dict[str, dict[str, int]] = {
            kind: {"count": 0, "cost_micro_usd": 0, "duration_ns": 0}
            for kind in ("capture", "validation", "review")
        }
        if refs is not None and not refs:
            return result
        with self._lock:
            if refs is None:
                rows = self._connection.execute(
                    "SELECT kind, COUNT(*) AS n, COALESCE(SUM(cost_micro_usd), 0) AS cost, "
                    "COALESCE(SUM(duration_ns), 0) AS duration FROM costs "
                    "WHERE scope_hash = ? GROUP BY kind",
                    (scope_hash,),
                ).fetchall()
            else:
                cleaned_refs = [_check_safe_token(item, label="cost ref") for item in refs]
                placeholders = ",".join("?" for _ in cleaned_refs)
                rows = self._connection.execute(
                    "SELECT kind, COUNT(*) AS n, COALESCE(SUM(cost_micro_usd), 0) AS cost, "
                    "COALESCE(SUM(duration_ns), 0) AS duration FROM costs "
                    f"WHERE scope_hash = ? AND ref IN ({placeholders}) GROUP BY kind",
                    (scope_hash, *cleaned_refs),
                ).fetchall()
        for row in rows:
            kind = str(row["kind"])
            if kind in result:
                result[kind] = {
                    "count": int(row["n"]),
                    "cost_micro_usd": int(row["cost"]),
                    "duration_ns": int(row["duration"]),
                }
        return result

    # -- proposals ---------------------------------------------------------

    def save_proposal(
        self,
        digest: str,
        payload: Mapping[str, Any],
        *,
        scope_hash: str,
        app: str,
        name: str,
        version: int,
        status: str,
        bundle_digest: str,
        review_digest: str,
        created_utc: str | None = None,
        updated_utc: str | None = None,
    ) -> ProposalSummary:
        self._require_open()
        for label, value in (
            ("digest", digest),
            ("bundle_digest", bundle_digest),
            ("review_digest", review_digest),
        ):
            if not isinstance(value, str) or _HEX64_RE.fullmatch(value) is None:
                raise LearningValidationError(f"{label} must be lowercase sha256")
        if _HEX64_RE.fullmatch(scope_hash) is None:
            raise LearningValidationError("proposal scope_hash must be lowercase sha256")
        if not isinstance(app, str) or _SAFE_NAME_RE.fullmatch(app) is None:
            raise LearningValidationError("proposal app is invalid")
        if not isinstance(name, str) or _SAFE_TOKEN_RE.fullmatch(name) is None:
            raise LearningValidationError("proposal name is invalid")
        if type(version) is not int or version < 1:
            raise LearningValidationError("proposal version must be a positive integer")
        if status not in (
            "DRAFT",
            "READY",
            "PUBLISHED",
            "FAILED",
            "DISABLED",
            "ROLLED_BACK",
            "INVALIDATED",
        ):
            raise LearningValidationError("proposal status is invalid")
        now_text = self._now_text()
        created = created_utc or now_text
        updated = updated_utc or now_text
        raw = canonical_json_bytes(dict(payload))
        path = self._proposal_path(digest)
        _check_secure_tree(self.proposals_dir, directory=True)
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM proposals WHERE digest = ?", (digest,)
            ).fetchone()
            if existing is not None:
                existing_raw = self._read_secure_file(path, max_bytes=1024 * 1024)
                if existing_raw != raw:
                    raise LearningConflictError("proposal content changed for the same digest")
            self._write_replace(path, raw)
            if existing is None:
                conn.execute(
                    "INSERT INTO proposals(digest, scope_hash, app, name, version, status, "
                    "bundle_digest, review_digest, created_utc, updated_utc) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        digest,
                        scope_hash,
                        app,
                        name,
                        version,
                        status,
                        bundle_digest,
                        review_digest,
                        created,
                        updated,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE proposals SET status = ?, review_digest = ?, updated_utc = ? "
                    "WHERE digest = ?",
                    (status, review_digest, updated, digest),
                )
        return ProposalSummary(
            digest=digest,
            scope_hash=scope_hash,
            app=app,
            name=name,
            version=version,
            status=status,
            bundle_digest=bundle_digest,
            review_digest=review_digest,
            created_utc=created,
            updated_utc=updated,
        )

    def load_proposal_payload(self, digest: str) -> dict[str, Any]:
        self._require_open()
        path = self._proposal_path(digest)
        parsed = self._read_canonical_json(path, label="proposal")
        return cast(dict[str, Any], parsed)

    def proposal_summary(self, digest: str) -> ProposalSummary:
        self._require_open()
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM proposals WHERE digest = ?", (digest,)
            ).fetchone()
        if row is None:
            raise LearningNotFoundError("proposal digest is not registered")
        return ProposalSummary(
            digest=str(row["digest"]),
            scope_hash=str(row["scope_hash"]),
            app=str(row["app"]),
            name=str(row["name"]),
            version=int(row["version"]),
            status=str(row["status"]),
            bundle_digest=str(row["bundle_digest"]),
            review_digest=str(row["review_digest"]),
            created_utc=str(row["created_utc"]),
            updated_utc=str(row["updated_utc"]),
        )

    def list_proposals(self, *, scope_hash: str | None = None) -> list[ProposalSummary]:
        self._require_open()
        with self._lock:
            if scope_hash is None:
                rows = self._connection.execute(
                    "SELECT * FROM proposals ORDER BY created_utc, digest"
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT * FROM proposals WHERE scope_hash = ? ORDER BY created_utc, digest",
                    (scope_hash,),
                ).fetchall()
        return [
            ProposalSummary(
                digest=str(row["digest"]),
                scope_hash=str(row["scope_hash"]),
                app=str(row["app"]),
                name=str(row["name"]),
                version=int(row["version"]),
                status=str(row["status"]),
                bundle_digest=str(row["bundle_digest"]),
                review_digest=str(row["review_digest"]),
                created_utc=str(row["created_utc"]),
                updated_utc=str(row["updated_utc"]),
            )
            for row in rows
        ]

    def set_proposal_status(
        self, digest: str, status: str, *, review_digest: str | None = None
    ) -> None:
        self._require_open()
        if status not in (
            "DRAFT",
            "READY",
            "PUBLISHED",
            "FAILED",
            "DISABLED",
            "ROLLED_BACK",
            "INVALIDATED",
        ):
            raise LearningValidationError("proposal status is invalid")
        with self._transaction() as conn:
            if review_digest is None:
                conn.execute(
                    "UPDATE proposals SET status = ?, updated_utc = ? WHERE digest = ?",
                    (status, self._now_text(), digest),
                )
            else:
                conn.execute(
                    "UPDATE proposals SET status = ?, review_digest = ?, updated_utc = ? "
                    "WHERE digest = ?",
                    (status, review_digest, self._now_text(), digest),
                )

    # -- replay reports ----------------------------------------------------

    def save_replay_report(self, digest: str, payload: Mapping[str, Any]) -> str:
        self._require_open()
        path = self._replay_path(digest)
        raw = canonical_json_bytes(dict(payload))
        _check_secure_tree(self.replays_dir, directory=True)
        with self._transaction() as conn:
            self._write_replace(path, raw)
            self._audit(conn, "replay_report_saved", ref=digest, now_text=self._now_text())
        return hashlib.sha256(raw).hexdigest()

    def load_replay_report(self, digest: str) -> tuple[dict[str, Any], str]:
        self._require_open()
        path = self._replay_path(digest)
        if not path.is_symlink() and not os.path.lexists(path):
            raise LearningNotFoundError("replay report is missing")
        raw = self._read_secure_file(path, max_bytes=1024 * 1024)
        parsed = parse_strict_json(raw, label="replay report")
        if not isinstance(parsed, dict):
            raise LearningIntegrityError("replay report must be a JSON object")
        if canonical_json_bytes(parsed) != raw:
            raise LearningIntegrityError("replay report is not canonical UTF-8 JSON")
        return cast(dict[str, Any], parsed), hashlib.sha256(raw).hexdigest()

    # -- learned bundle metadata ------------------------------------------

    def add_learned_bundle(
        self,
        *,
        name: str,
        app: str,
        scope_hash: str,
        digest: str,
        proposal_digest: str,
        review_digest: str,
        review_ref: str,
        trace_ids: Sequence[str],
        source_task_ids: Sequence[str],
        status: str = "ACTIVE",
    ) -> None:
        self._require_open()
        if status not in (
            "ACTIVE",
            "SUPERSEDED",
            "DISABLED_PENDING_REVIEW",
            "REVOKED",
            "ROLLED_BACK",
        ):
            raise LearningValidationError("learned bundle status is invalid")
        now_text = self._now_text()
        with self._transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM learned_bundles WHERE scope_hash = ? AND app = ? AND name = ? "
                "AND digest = ?",
                (scope_hash, app, name, digest),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["proposal_digest"]) != proposal_digest
                    or str(existing["review_digest"]) != review_digest
                ):
                    raise LearningConflictError(
                        "learned bundle digest conflicts with different review metadata"
                    )
                conn.execute(
                    "UPDATE learned_bundles SET status = ?, updated_utc = ? "
                    "WHERE scope_hash = ? AND app = ? AND name = ? AND digest = ?",
                    (status, now_text, scope_hash, app, name, digest),
                )
            else:
                conn.execute(
                    "INSERT INTO learned_bundles(name, app, scope_hash, digest, proposal_digest, "
                    "review_digest, status, review_ref, trace_ids_json, source_task_ids_json, "
                    "created_utc, updated_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        name,
                        app,
                        scope_hash,
                        digest,
                        proposal_digest,
                        review_digest,
                        status,
                        review_ref,
                        canonical_json_bytes(sorted(set(trace_ids))).decode("utf-8"),
                        canonical_json_bytes(sorted(set(source_task_ids))).decode("utf-8"),
                        now_text,
                        now_text,
                    ),
                )
            self._audit(
                conn,
                "learned_bundle_status",
                scope_value=scope_hash,
                ref=digest,
                reason=status,
                now_text=now_text,
            )

    def learned_bundles(
        self,
        *,
        scope_hash: str | None = None,
        app: str | None = None,
        name: str | None = None,
    ) -> list[dict[str, Any]]:
        self._require_open()
        clauses: list[str] = []
        params: list[Any] = []
        if scope_hash is not None:
            clauses.append("scope_hash = ?")
            params.append(scope_hash)
        if app is not None:
            clauses.append("app = ?")
            params.append(app)
        if name is not None:
            clauses.append("name = ?")
            params.append(name)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._connection.execute(
                f"SELECT * FROM learned_bundles {where} ORDER BY created_utc, digest",
                tuple(params),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                trace_ids = [str(item) for item in json.loads(str(row["trace_ids_json"]))]
                source_ids = [str(item) for item in json.loads(str(row["source_task_ids_json"]))]
            except (ValueError, TypeError) as exc:
                raise LearningIntegrityError("stored learned bundle links are malformed") from exc
            result.append(
                {
                    "name": str(row["name"]),
                    "app": str(row["app"]),
                    "scope_hash": str(row["scope_hash"]),
                    "digest": str(row["digest"]),
                    "proposal_digest": str(row["proposal_digest"]),
                    "review_digest": str(row["review_digest"]),
                    "status": str(row["status"]),
                    "review_ref": str(row["review_ref"]),
                    "trace_ids": trace_ids,
                    "source_task_ids": source_ids,
                    "created_utc": str(row["created_utc"]),
                    "updated_utc": str(row["updated_utc"]),
                }
            )
        return result

    def set_learned_bundle_status(
        self,
        *,
        scope_hash: str,
        app: str,
        name: str,
        digest: str,
        status: str,
        reason: str,
    ) -> None:
        self._require_open()
        if status not in (
            "ACTIVE",
            "SUPERSEDED",
            "DISABLED_PENDING_REVIEW",
            "REVOKED",
            "ROLLED_BACK",
        ):
            raise LearningValidationError("learned bundle status is invalid")
        now_text = self._now_text()
        with self._transaction() as conn:
            conn.execute(
                "UPDATE learned_bundles SET status = ?, updated_utc = ? "
                "WHERE scope_hash = ? AND app = ? AND name = ? AND digest = ?",
                (status, now_text, scope_hash, app, name, digest),
            )
            self._audit(
                conn,
                "learned_bundle_status",
                scope_value=scope_hash,
                ref=digest,
                reason=_check_safe_token(reason, label="reason"),
                now_text=now_text,
            )

    def supersede_active_bundles(
        self, *, scope_hash: str, app: str, name: str, active_digest: str
    ) -> None:
        self._require_open()
        now_text = self._now_text()
        with self._transaction() as conn:
            conn.execute(
                "UPDATE learned_bundles SET status = 'SUPERSEDED', updated_utc = ? "
                "WHERE scope_hash = ? AND app = ? AND name = ? AND digest != ? "
                "AND status = 'ACTIVE'",
                (now_text, scope_hash, app, name, active_digest),
            )

    # -- revocation / reconciliation log ----------------------------------

    def record_revocation(
        self,
        *,
        scope_hash: str,
        app: str,
        name: str,
        digest: str,
        reason: str,
    ) -> int:
        self._require_open()
        safe_reason = _check_safe_token(reason, label="revocation reason")
        now_text = self._now_text()
        with self._transaction() as conn:
            cursor = conn.execute(
                "INSERT INTO revocations(scope_hash, app, name, digest, reason, created_utc) "
                "VALUES(?,?,?,?,?,?)",
                (scope_hash, app, name, digest, safe_reason, now_text),
            )
            self._audit(
                conn,
                "active_digest_revoked",
                scope_value=scope_hash,
                ref=digest,
                reason=safe_reason,
                now_text=now_text,
            )
            return int(cursor.lastrowid or 0)

    def pending_revocations(self, *, scope_hash: str, app: str, name: str) -> list[dict[str, Any]]:
        self._require_open()
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM revocations WHERE scope_hash = ? AND app = ? AND name = ? "
                "AND reconciled_utc IS NULL ORDER BY id",
                (scope_hash, app, name),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "digest": str(row["digest"]),
                "reason": str(row["reason"]),
                "created_utc": str(row["created_utc"]),
            }
            for row in rows
        ]

    def revocation_record(self, revocation_id: int) -> dict[str, Any]:
        self._require_open()
        if type(revocation_id) is not int or revocation_id < 1:
            raise LearningValidationError("revocation id must be a positive integer")
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM revocations WHERE id = ?", (revocation_id,)
            ).fetchone()
        if row is None:
            raise LearningNotFoundError("revocation record does not exist")
        return {
            "id": int(row["id"]),
            "scope_hash": str(row["scope_hash"]),
            "app": str(row["app"]),
            "name": str(row["name"]),
            "digest": str(row["digest"]),
            "reason": str(row["reason"]),
            "created_utc": str(row["created_utc"]),
            "reconciled_utc": row["reconciled_utc"],
            "reconciled_by": row["reconciled_by"],
        }

    def reconcile_revocation(
        self,
        revocation_id: int,
        *,
        reconciled_by: str,
        scope_value: str | None = None,
        expected_digest: str | None = None,
    ) -> None:
        self._require_open()
        if type(revocation_id) is not int or revocation_id < 1:
            raise LearningValidationError("revocation id must be a positive integer")
        safe_by = _check_safe_token(reconciled_by, label="reconciled_by")
        now_text = self._now_text()
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM revocations WHERE id = ?", (revocation_id,)
            ).fetchone()
            if row is None:
                raise LearningNotFoundError("revocation record does not exist")
            if scope_value is not None and str(row["scope_hash"]) != scope_value:
                raise LearningPermissionError("revocation record belongs to another scope")
            if expected_digest is not None and str(row["digest"]) != expected_digest:
                raise LearningValidationError("revocation digest evidence mismatch")
            if row["reconciled_utc"] is not None:
                raise LearningConflictError("revocation record is already reconciled")
            # Require actual persisted evidence: the disabled/revoked learned
            # bundle row and its revocation audit row must both exist in scope.
            bundle_row = conn.execute(
                "SELECT status FROM learned_bundles WHERE scope_hash = ? AND app = ? "
                "AND name = ? AND digest = ?",
                (
                    str(row["scope_hash"]),
                    str(row["app"]),
                    str(row["name"]),
                    str(row["digest"]),
                ),
            ).fetchone()
            if bundle_row is None:
                raise LearningValidationError("no matching learned bundle evidence exists")
            audit_row = conn.execute(
                "SELECT 1 FROM audit WHERE kind = 'active_digest_revoked' AND scope_hash = ? "
                "AND ref = ?",
                (str(row["scope_hash"]), str(row["digest"])),
            ).fetchone()
            if audit_row is None:
                raise LearningValidationError("no matching revocation audit evidence exists")
            conn.execute(
                "UPDATE revocations SET reconciled_utc = ?, reconciled_by = ? WHERE id = ?",
                (now_text, safe_by, revocation_id),
            )
            self._audit(
                conn,
                "revocation_reconciled",
                scope_value=str(row["scope_hash"]),
                ref=str(row["digest"]),
                reason="operator_reconciled",
                now_text=now_text,
            )

    def audit_rows(self, *, limit: int = 100) -> list[dict[str, Any]]:
        self._require_open()
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            {
                "seq": int(row["seq"]),
                "kind": str(row["kind"]),
                "scope_hash": row["scope_hash"],
                "ref": row["ref"],
                "reason": row["reason"],
                "created_utc": str(row["created_utc"]),
            }
            for row in rows
        ]

    def deleted_source(self, source_task_id: str) -> bool:
        self._require_open()
        with self._lock:
            row = self._connection.execute(
                "SELECT 1 FROM deleted_sources WHERE source_task_id = ?", (source_task_id,)
            ).fetchone()
        return row is not None

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._connection.close()
            except sqlite3.Error as exc:
                raise LearningStorageError("unable to close learning store") from exc
            finally:
                self._closed = True


# ---------------------------------------------------------------------------
# Capture session/manager
# ---------------------------------------------------------------------------


class CaptureSession:
    """One explicitly consented capture session with a continuous indicator."""

    def __init__(
        self,
        *,
        consent: CaptureConsent,
        store: LearningStore,
        scope: Scope,
        profile: str,
        now_ns: Callable[[], int] | None = None,
        listener: Callable[[CaptureIndicator], None] | None = None,
    ) -> None:
        if not isinstance(consent, CaptureConsent):
            raise LearningPermissionError("capture requires explicit typed consent")
        if not isinstance(store, LearningStore):
            raise LearningStorageError("capture requires a private learning store")
        if not isinstance(scope, Scope):
            raise LearningValidationError("capture requires a validated Scope")
        if profile != consent.profile:
            raise LearningPermissionError("capture profile differs from consent")
        if scope_hash(scope) != consent.scope_hash:
            raise LearningPermissionError("capture scope differs from consent")
        self.consent = consent
        self.store = store
        self.scope = scope
        self.profile = profile
        self.session_id = consent.session_id
        self._now_ns = now_ns or (lambda: 0)
        self._listener = listener
        self._active = False
        self._status = CaptureStatus.OFF
        self._indicator = CaptureIndicator(
            active=False, profile=None, scope_hash=None, session_id=None, changed_ns=0
        )
        self._admissions: list[TraceAdmission] = []
        self._rejected: list[str] = []

    @classmethod
    def start(
        cls,
        store_root: str | Path | None,
        consent: CaptureConsent,
        *,
        scope: Scope,
        profile: str,
        clock: Callable[[], datetime] | None = None,
        now_ns: Callable[[], int] | None = None,
        listener: Callable[[CaptureIndicator], None] | None = None,
        allowed_roots: Sequence[str | Path] = (),
    ) -> CaptureSession:
        if not isinstance(consent, CaptureConsent):
            raise LearningPermissionError("capture requires explicit typed consent")
        if not isinstance(scope, Scope):
            raise LearningValidationError("capture requires a validated Scope")
        if profile != consent.profile or scope_hash(scope) != consent.scope_hash:
            raise LearningPermissionError("capture consent binding mismatch")
        store = LearningStore(store_root, clock=clock, allowed_roots=allowed_roots)
        session = cls(
            consent=consent,
            store=store,
            scope=scope,
            profile=profile,
            now_ns=now_ns,
            listener=listener,
        )
        session.store.record_consent(
            session.session_id,
            profile=profile,
            scope_value=consent.scope_hash,
            granted_utc=format_rfc3339_utc(_now_utc(clock)),
        )
        session._set_active(True, CaptureStatus.ACTIVE)
        return session

    @property
    def active(self) -> bool:
        return self._active

    @property
    def status(self) -> str:
        return self._status

    @property
    def indicator(self) -> CaptureIndicator:
        return self._indicator

    @property
    def admissions(self) -> tuple[TraceAdmission, ...]:
        return tuple(self._admissions)

    @property
    def rejected_reasons(self) -> tuple[str, ...]:
        return tuple(self._rejected)

    def _set_active(self, active: bool, status: str) -> None:
        self._active = active
        self._status = status
        now = self._now_ns()
        self._indicator = CaptureIndicator(
            active=active,
            profile=self.profile if active else None,
            scope_hash=self.consent.scope_hash if active else None,
            session_id=self.session_id if active else None,
            changed_ns=now,
        )
        if self._listener is not None:
            self._listener(self._indicator)

    def observe_verified(self, event: VerifiedRunEvent) -> TraceAdmission:
        """Accept one typed verified controller event; reject invalid records."""
        if not self._active:
            admission = TraceAdmission(accepted=False, rejected_reason="capture_inactive")
            self._admissions.append(admission)
            self._rejected.append("capture_inactive")
            return admission
        if not _is_typed_verified_event(event):
            admission = TraceAdmission(accepted=False, rejected_reason="typed_event_required")
            self._admissions.append(admission)
            self._rejected.append("typed_event_required")
            return admission
        parsed = event
        if parsed.scope_hash != self.consent.scope_hash or parsed.family != self.profile:
            admission = TraceAdmission(accepted=False, rejected_reason="consent_binding_mismatch")
            self._admissions.append(admission)
            self._rejected.append("consent_binding_mismatch")
            return admission
        admission = self.store.record_trace(parsed, session_id=self.session_id)
        self._admissions.append(admission)
        if not admission.accepted and admission.rejected_reason:
            self._rejected.append(admission.rejected_reason)
        return admission

    def close(self) -> None:
        if self._active:
            self._set_active(False, CaptureStatus.CLOSED)
            with contextlib.suppress(Exception):
                self.store.close_consent(self.session_id)

    def withdraw(
        self,
        *,
        registry: Any | None = None,
        operator: Any | None = None,
    ) -> WithdrawReport:
        """Withdraw consent, purge this session immediately and indicate OFF."""
        report = self.store.withdraw_session(
            self.session_id,
            reason="consent_withdrawn",
            registry=registry,
            scope=self.scope,
            operator=operator,
        )
        self._set_active(False, CaptureStatus.WITHDRAWN)
        return report

    def record_cost(
        self, *, cost_micro_usd: int = 0, duration_ns: int = 0, ref: str | None = None
    ) -> None:
        self.store.record_cost(
            "capture",
            scope_hash=self.consent.scope_hash,
            cost_micro_usd=cost_micro_usd,
            duration_ns=duration_ns,
            ref=ref,
        )


class CaptureManager:
    """Off-by-default capture gate: no store/session exists until consent."""

    def __init__(
        self,
        store_root: str | Path | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        now_ns: Callable[[], int] | None = None,
        listener: Callable[[CaptureIndicator], None] | None = None,
        allowed_roots: Sequence[str | Path] = (),
    ) -> None:
        self.store_root = store_root if store_root is not None else default_learning_root()
        self._clock = clock
        self._now_ns = now_ns or (lambda: 0)
        self._listener = listener
        self._allowed_roots = tuple(allowed_roots)
        self._session: CaptureSession | None = None
        self._indicator = CaptureIndicator(
            active=False, profile=None, scope_hash=None, session_id=None, changed_ns=0
        )
        self._store: LearningStore | None = None

    @property
    def active(self) -> bool:
        return self._session is not None and self._session.active

    @property
    def indicator(self) -> CaptureIndicator:
        return self._indicator

    @property
    def session(self) -> CaptureSession | None:
        return self._session

    @property
    def store(self) -> LearningStore | None:
        return self._store

    def _notify(self, indicator: CaptureIndicator) -> None:
        self._indicator = indicator
        if self._listener is not None:
            self._listener(indicator)

    def begin(self, consent: CaptureConsent, *, scope: Scope, profile: str) -> CaptureSession:
        if not isinstance(consent, CaptureConsent):
            raise LearningPermissionError("capture requires explicit typed consent")
        if self._session is not None and self._session.active:
            raise LearningBlockedError("a capture session is already active")
        if self._store is not None:
            with contextlib.suppress(Exception):
                self._store.close()
        session = CaptureSession.start(
            self.store_root,
            consent,
            scope=scope,
            profile=profile,
            clock=self._clock,
            now_ns=self._now_ns,
            listener=self._notify,
            allowed_roots=self._allowed_roots,
        )
        self._store = session.store
        self._session = session
        return session

    def observe_verified(self, event: VerifiedRunEvent) -> TraceAdmission:
        if self._session is None or not self._session.active:
            return TraceAdmission(accepted=False, rejected_reason="capture_inactive")
        return self._session.observe_verified(event)

    def close(self) -> None:
        session = self._session
        if session is not None:
            session.close()
        if self._store is not None:
            with contextlib.suppress(Exception):
                self._store.close()
            self._store = None
        self._session = None
        if session is None:
            self._notify(
                CaptureIndicator(
                    active=False,
                    profile=None,
                    scope_hash=None,
                    session_id=None,
                    changed_ns=self._now_ns(),
                )
            )

    def withdraw(
        self,
        *,
        registry: Any | None = None,
        operator: Any | None = None,
    ) -> WithdrawReport | None:
        session = self._session
        if session is None:
            return None
        report = session.withdraw(registry=registry, operator=operator)
        if session.store.closed is False:
            with contextlib.suppress(Exception):
                session.store.close()
        self._store = None
        self._session = None
        return report
