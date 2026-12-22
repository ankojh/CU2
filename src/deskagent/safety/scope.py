"""Authority scope, taint flows and shared decision records for ticket 03.

This module is deliberately free of display, provider and OS side effects.
It defines the local data that policy classification intersects: the current
scope/account, trusted target and operation metadata, source-to-destination
content flows, watchdog health and the RAM-only decision record that a permit
is later bound to.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..contracts.actions import Effect, Intent, StepOp
from ..contracts.errors import ContractError, ErrorCode
from ..contracts.types import JsonScalar, Lane, Scope
from .stop import StopController, WatchdogHealth

__all__ = [
    "DECISIONS",
    "ApprovalError",
    "ContentFlow",
    "ContentSink",
    "DataSource",
    "Decision",
    "DecisionRecord",
    "DecisionStore",
    "MemberSpec",
    "OperationSpec",
    "PermitError",
    "PolicyDenied",
    "ProfileError",
    "SafetyError",
    "Surface",
    "TargetSpec",
    "canonical_digest",
    "canonical_json_bytes",
    "decision_operation_bytes",
    "intent_canonical_bytes",
    "operation_payload",
]


class SafetyError(ContractError):
    """Base refusal for safety policy, approval and permit failures."""

    code = ErrorCode.REFUSAL


class PolicyDenied(SafetyError):
    """Local policy denied the operation or no classification was available."""


class ProfileError(SafetyError):
    """The local safety profile is missing, malformed or overly permissive."""


class ApprovalError(SafetyError):
    """A local approval is absent, expired, altered or already consumed."""


class PermitError(SafetyError):
    """A permit is forged, expired, revoked, mismatched or already consumed."""


class DataSource(StrEnum):
    """Where content came from before a model or action sees it."""

    USER = "user"
    TRUSTED_READ = "trusted_read"
    SCREEN = "screen"
    DOM = "dom"
    CLIPBOARD = "clipboard"
    OCR = "ocr"
    EMAIL = "email"
    DOWNLOAD = "download"
    TOOL_RESULT = "tool_result"
    UNTRUSTED = "untrusted"
    UNKNOWN = "unknown"


class ContentSink(StrEnum):
    """Where content is about to move."""

    FIELD = "field"
    CLIPBOARD = "clipboard"
    FILE = "file"
    BROWSER = "browser"
    TOOL = "tool"
    NETWORK = "network"
    OS = "os"
    MODEL = "model"
    UNKNOWN = "unknown"


def _coerce_source(value: DataSource | str) -> DataSource:
    if isinstance(value, DataSource):
        return value
    try:
        return DataSource(str(value).strip().lower())
    except ValueError:
        return DataSource.UNKNOWN


def _coerce_sink(value: ContentSink | str) -> ContentSink:
    if isinstance(value, ContentSink):
        return value
    try:
        return ContentSink(str(value).strip().lower())
    except ValueError:
        return ContentSink.UNKNOWN


def _coerce_effect(value: Effect | str | None) -> Effect | None:
    if value is None:
        return None
    if isinstance(value, Effect):
        return value
    try:
        return Effect(str(value).strip().lower())
    except ValueError:
        return Effect.DENY


def _coerce_tags(values: Iterable[str] | None) -> frozenset[str]:
    if values is None:
        return frozenset()
    return frozenset(str(item).strip().lower() for item in values if str(item).strip())


@dataclass(frozen=True)
class ContentFlow:
    """One explicit source-to-destination content movement."""

    source: DataSource
    destination: ContentSink

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", _coerce_source(self.source))
        object.__setattr__(self, "destination", _coerce_sink(self.destination))


@dataclass(frozen=True)
class TargetSpec:
    """Trusted local description of an issued target.

    Page text can only make these checks stricter; a label mentioning a
    sensitive word is treated as sensitive even when the metadata misses it.
    """

    ref: str
    role: str = "button"
    label: str = ""
    display_target: str | None = None
    visible: bool = True
    enabled: bool = True
    field_kind: str | None = None
    click_effect: Effect | None = None
    effect: Effect | None = None
    tags: frozenset[str] = field(default_factory=frozenset)
    form_submit: bool = False
    autosave: bool = False
    autosave_effect: Effect | None = None
    reversible: bool = False
    recipient: str | None = None
    diff: str | None = None
    amount: str | None = None
    protected: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "tags", _coerce_tags(self.tags))
        object.__setattr__(self, "click_effect", _coerce_effect(self.click_effect))
        object.__setattr__(self, "effect", _coerce_effect(self.effect))
        object.__setattr__(self, "autosave_effect", _coerce_effect(self.autosave_effect))
        if self.field_kind is not None:
            object.__setattr__(self, "field_kind", self.field_kind.strip().lower())
        if self.role:
            object.__setattr__(self, "role", self.role.strip().lower())
        if self.display_target is not None:
            if not isinstance(self.display_target, str):
                raise ValueError("display_target must be text or None")
            cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", self.display_target)
            cleaned = re.sub(r"(?is)<(script|style)\b[^>]*>.*?</\1\s*>", " ", cleaned)
            cleaned = re.sub(r"<[^<>]{0,512}>", " ", cleaned)
            cleaned = cleaned.replace("<", " ").replace(">", " ")
            cleaned = re.sub(r"\s+", " ", cleaned).strip()
            object.__setattr__(self, "display_target", cleaned[:160] if cleaned else None)


@dataclass(frozen=True)
class MemberSpec:
    """One member of a skill or batch; every member must be checked."""

    id: str
    effect: Effect
    op: StepOp | str | None = None
    target: str = ""
    registered: bool = True
    known_effect: bool = True
    reversible: bool = False
    tags: frozenset[str] = field(default_factory=frozenset)
    recipient: str | None = None
    diff: str | None = None
    amount: str | None = None
    role: str | None = None
    field_kind: str | None = None
    blocked_reason: str | None = None

    def __post_init__(self) -> None:
        effect = _coerce_effect(self.effect)
        object.__setattr__(self, "effect", effect if effect is not None else Effect.DENY)
        if self.op is not None and not isinstance(self.op, StepOp):
            with contextlib.suppress(ValueError):
                object.__setattr__(self, "op", StepOp(str(self.op)))
        object.__setattr__(self, "tags", _coerce_tags(self.tags))
        if self.role is not None:
            object.__setattr__(self, "role", self.role.strip().lower())
        if self.field_kind is not None:
            object.__setattr__(self, "field_kind", self.field_kind.strip().lower())


@dataclass(frozen=True)
class OperationSpec:
    """Registered operation whose effect is known locally."""

    id: str
    effect: Effect
    reversible: bool = False
    known_effect: bool = True
    tags: frozenset[str] = field(default_factory=frozenset)
    recipient: str | None = None
    diff: str | None = None
    amount: str | None = None
    resource_version: int | None = None
    members: tuple[MemberSpec, ...] = ()
    role: str | None = None
    field_kind: str | None = None
    parameters: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        effect = _coerce_effect(self.effect)
        object.__setattr__(self, "effect", effect if effect is not None else Effect.DENY)
        object.__setattr__(self, "tags", _coerce_tags(self.tags))
        object.__setattr__(self, "members", tuple(self.members))
        object.__setattr__(self, "parameters", tuple(self.parameters))
        if self.role is not None:
            object.__setattr__(self, "role", self.role.strip().lower())
        if self.field_kind is not None:
            object.__setattr__(self, "field_kind", self.field_kind.strip().lower())


@dataclass(frozen=True)
class Surface:
    """Local surface context supplied by the driver and policy owner.

    ``scope``, ``account`` and ``watchdog`` are trusted local data. A page,
    DOM or model reply cannot populate or widen them.
    """

    scope: Scope | None = None
    account: str | None = None
    lane: Lane | str | None = None
    surface: str = "surface"
    origin: str | None = None
    domain: str | None = None
    targets: Mapping[str, TargetSpec] = field(default_factory=dict)
    operation: OperationSpec | None = None
    operations: Mapping[str, OperationSpec] = field(default_factory=dict)
    batch: tuple[MemberSpec, ...] = ()
    requested_rules: tuple[str, ...] = ()
    profile: Any = None
    profile_path: Path | None = None
    controller: StopController | None = None
    authority: Any = None
    watchdog: WatchdogHealth | None = None
    physical: bool = False
    attended: bool = True
    unattended: bool = False
    form_submit_on_enter: bool = False
    autosave_effect: Effect = Effect.COMMIT
    slot_bindings: Mapping[str, str] = field(default_factory=dict)
    content_source: DataSource | str | None = None
    content_destination: ContentSink | str | None = None
    content_flows: tuple[ContentFlow, ...] = ()
    allowed_recipients: tuple[str, ...] | None = None
    resource_version: int | None = None
    tags: frozenset[str] = field(default_factory=frozenset)
    protected: bool = False
    diff: str | None = None
    recipient: str | None = None
    amount: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "batch", tuple(self.batch))
        object.__setattr__(self, "requested_rules", tuple(self.requested_rules))
        object.__setattr__(self, "targets", dict(self.targets))
        object.__setattr__(self, "operations", dict(self.operations))
        object.__setattr__(self, "slot_bindings", dict(self.slot_bindings))
        object.__setattr__(self, "tags", _coerce_tags(self.tags))
        object.__setattr__(
            self, "autosave_effect", _coerce_effect(self.autosave_effect) or Effect.COMMIT
        )
        object.__setattr__(
            self,
            "content_flows",
            tuple(
                flow if isinstance(flow, ContentFlow) else ContentFlow(flow[0], flow[1])
                for flow in self.content_flows
            ),
        )
        if self.content_source is not None:
            object.__setattr__(self, "content_source", _coerce_source(self.content_source))
        if self.content_destination is not None:
            object.__setattr__(self, "content_destination", _coerce_sink(self.content_destination))
        if self.allowed_recipients is not None:
            object.__setattr__(
                self, "allowed_recipients", tuple(str(item) for item in self.allowed_recipients)
            )
        if self.lane is not None and not isinstance(self.lane, Lane):
            with contextlib.suppress(ValueError):
                object.__setattr__(self, "lane", Lane(str(self.lane)))


def canonical_json_bytes(value: Any) -> bytes:
    """Deterministic UTF-8 canonical JSON used for RAM approval bindings."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def intent_canonical_bytes(intent: Intent) -> bytes:
    return canonical_json_bytes(intent.model_dump(mode="json"))


def intent_digest(intent: Intent) -> str:
    return hashlib.sha256(intent_canonical_bytes(intent)).hexdigest()


@dataclass(frozen=True)
class Decision:
    """Result of intersecting all local policy inputs."""

    allowed: bool
    effect: Effect
    reason: str
    reasons: tuple[str, ...]
    action_id: str
    task_id: str
    policy_revision: int
    profile_digest: str
    scope_id: str | None
    account: str | None
    resource_version: int
    epoch: int
    requires_approval: bool
    required_display_fields: tuple[str, ...]
    display: Mapping[str, str | None]
    resolved_values: Mapping[str, JsonScalar]
    registered_operation: bool
    reversible: bool
    intent_digest: str
    operation_digest: str

    def with_reason(self, *extra: str, allowed: bool | None = None) -> Decision:
        merged = tuple(dict.fromkeys((*self.reasons, *extra)))
        return replace(
            self,
            allowed=self.allowed if allowed is None else allowed,
            effect=self.effect if allowed is not False else Effect.DENY,
            reason=merged[-1] if merged else self.reason,
            reasons=merged,
        )


@dataclass(frozen=True)
class DecisionRecord:
    """RAM-only linkage from a classified intent to its local decision context."""

    decision: Decision
    controller: StopController
    authority: Any | None = None
    profile_path: str | None = None
    profile_digest: str | None = None
    created_ns: int = 0


class DecisionStore:
    """Thread-safe one-slot-per-action store for classified decisions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._records: dict[str, DecisionRecord] = {}

    def put(self, record: DecisionRecord) -> None:
        with self._lock:
            self._records[record.decision.action_id] = record

    def pop(self, action_id: str) -> DecisionRecord | None:
        with self._lock:
            return self._records.pop(action_id, None)

    def peek(self, action_id: str) -> DecisionRecord | None:
        with self._lock:
            return self._records.get(action_id)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()


DECISIONS = DecisionStore()


def operation_payload(decision: Decision, intent: Intent) -> dict[str, Any]:
    """Canonical approval payload binding values, versions, task and epoch."""
    display_keys = ("account", "recipient", "target", "diff", "amount")
    return {
        "v": 1,
        "intent": intent.model_dump(mode="json"),
        "effect": decision.effect.value,
        "registered_operation": decision.registered_operation,
        "reversible": decision.reversible,
        "resolved_values": dict(sorted(decision.resolved_values.items())),
        "display": {key: decision.display.get(key) for key in display_keys},
        "required_display_fields": list(decision.required_display_fields),
        "resource_version": decision.resource_version,
        "policy_revision": decision.policy_revision,
        "profile_digest": decision.profile_digest,
        "task_id": decision.task_id,
        "epoch": decision.epoch,
        "scope_id": decision.scope_id,
        "account": decision.account,
    }


def decision_operation_bytes(decision: Decision, intent: Intent) -> bytes:
    return canonical_json_bytes(operation_payload(decision, intent))
