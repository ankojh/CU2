"""Trusted scope/fingerprint/anchor/slot/grant matching for reviewed skills.

``match(task, obs)`` returns only compatibility candidates: exact scope,
capability fingerprint, entry state, required anchor uniqueness, typed slots
and current local grant must all agree.  A direct invocation additionally
requires an explicit local :class:`ExplicitSkillCommand` and a unique match;
natural-language offers expose at most three descriptions to the single
planner.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, cast
from urllib.parse import urlsplit

from ..contracts.errors import ErrorCode
from ..contracts.types import (
    JsonScalar,
    Node,
    Observation,
    Scope,
    SlotKind,
    SlotOrigin,
    Task,
)
from .registry import KnowledgeRegistry, LoadedBundle, scope_hash
from .schema import Anchor, MapDocument, Screen
from .validate import (
    KnowledgeError,
    KnowledgePermissionError,
    KnowledgeScopeError,
    KnowledgeValidationError,
    evaluate_rules,
)

__all__ = [
    "AnchorBinding",
    "Candidate",
    "ExplicitSkillCommand",
    "Grant",
    "KnowledgeMatchError",
    "KnowledgeMatcher",
    "MatchContext",
    "ScreenMatch",
    "effective_trusted_facts",
    "match",
    "match_anchor",
    "match_screen",
    "observation_evidence_facts",
    "rule_trusted_facts",
]

_RESERVED_RULE_FACT_KEYS = frozenset(
    {
        "profile_version",
        "origin",
        "bundle_id",
        "account_scope",
        "locale",
        "app_build",
        "screen",
        "scope_hash",
    }
)
_TRUSTED_SCOPE_ORIGIN_BINDINGS: frozenset[tuple[str, str]] = frozenset(
    {("orders", "orders.search@1")}
)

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
_SLOT_KIND_MAP: dict[str, SlotKind] = {
    "text": SlotKind.TEXT,
    "int": SlotKind.INT,
    "bool": SlotKind.BOOL,
    "resource": SlotKind.RESOURCE,
}


class KnowledgeMatchError(KnowledgeError):
    """No safe match or a unique/precondition/fingerprint mismatch."""

    code = ErrorCode.STALE

    def __init__(self, message: str, *, reason: str = "no_match") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class Grant:
    """Current local grant intersection supplied by the trusted runtime."""

    profile: str | None = None
    account_scope: str | None = None
    allowed_operations: frozenset[str] | None = None
    allowed_skills: frozenset[str] | None = None
    revoked: bool = False
    denied: bool = False
    policy_revision: int | None = None

    def allows_operation(self, operation_id: str) -> bool:
        if self.revoked or self.denied:
            return False
        return self.allowed_operations is None or operation_id in self.allowed_operations

    def allows_skill(self, name: str) -> bool:
        if self.revoked or self.denied:
            return False
        return self.allowed_skills is None or name in self.allowed_skills


@dataclass(frozen=True)
class MatchContext:
    """Trusted local matcher inputs; never populated from a planner reply."""

    scope: Scope
    profile_version: str
    locale: str
    origin: str | None = None
    bundle_id: str | None = None
    app_build: str | None = None
    account_scope: str | None = None
    screen: str | None = None
    trusted_facts: Mapping[str, Any] = field(default_factory=dict)
    now_utc: datetime | str | None = None
    grant: Grant | None = None


@dataclass(frozen=True)
class Candidate:
    """One compatible reviewed skill description (no slot values included)."""

    digest: str
    name: str
    version: int
    app: str
    scope_hash: str
    entry: str
    description: str
    requires_confirmation: bool = False
    additional_checks: tuple[str, ...] = ()


@dataclass(frozen=True)
class AnchorBinding:
    anchor: Anchor
    node: Node | None
    operation: str | None


@dataclass(frozen=True)
class ScreenMatch:
    screen: Screen
    anchors: Mapping[str, AnchorBinding]
    facts: Mapping[str, JsonScalar]


class ExplicitSkillCommand:
    """Opaque local trusted-profile command; direct invocation requires unique match."""

    __slots__ = ("_digest", "_nonce", "_scope_id", "_skill_name", "_task_id")
    _task_id: str
    _scope_id: str
    _skill_name: str
    _digest: str | None
    _nonce: str

    def __init__(
        self,
        *,
        task_id: str,
        scope_id: str,
        skill_name: str,
        digest: str | None = None,
    ) -> None:
        if not isinstance(task_id, str) or not task_id:
            raise KnowledgePermissionError("explicit command requires a task id")
        if not isinstance(scope_id, str) or not scope_id:
            raise KnowledgePermissionError("explicit command requires a scope id")
        if not isinstance(skill_name, str) or "." not in skill_name:
            raise KnowledgePermissionError("explicit command requires a skill name")
        if digest is not None and (not isinstance(digest, str) or len(digest) != 64):
            raise KnowledgePermissionError("explicit command digest is malformed")
        object.__setattr__(self, "_task_id", task_id)
        object.__setattr__(self, "_scope_id", scope_id)
        object.__setattr__(self, "_skill_name", skill_name)
        object.__setattr__(self, "_digest", digest)
        object.__setattr__(self, "_nonce", uuid.uuid4().hex)

    def __setattr__(self, name: str, value: Any) -> None:
        del name, value
        raise TypeError("ExplicitSkillCommand is immutable")

    def __reduce__(self) -> Any:
        raise TypeError("ExplicitSkillCommand cannot be serialized")

    def __copy__(self) -> ExplicitSkillCommand:
        raise TypeError("ExplicitSkillCommand cannot be copied")

    def __deepcopy__(self, memo: object) -> ExplicitSkillCommand:
        del memo
        raise TypeError("ExplicitSkillCommand cannot be copied")

    def __repr__(self) -> str:
        return f"<ExplicitSkillCommand skill={object.__getattribute__(self, '_skill_name')}>"

    @property
    def task_id(self) -> str:
        return str(object.__getattribute__(self, "_task_id"))

    @property
    def scope_id(self) -> str:
        return str(object.__getattribute__(self, "_scope_id"))

    @property
    def skill_name(self) -> str:
        return str(object.__getattribute__(self, "_skill_name"))

    @property
    def digest(self) -> str | None:
        value = object.__getattribute__(self, "_digest")
        return str(value) if value is not None else None


def _normalize_http_origin(value: str) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if any(ord(char) < 32 for char in text) or "://" not in text:
        return None
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or parsed.username or parsed.password:
        return None
    host = parsed.hostname
    if host is None:
        return None
    host = host.rstrip(".").lower()
    if not host or "/" in host or ".." in host:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return None
    default_port = 443 if scheme == "https" else 80
    host_text = f"[{host}]" if ":" in host else host
    if port == default_port:
        return f"{scheme}://{host_text}"
    return f"{scheme}://{host_text}:{port}"


def _validate_trusted_facts(
    trusted_facts: Mapping[str, Any],
) -> dict[str, JsonScalar]:
    clean: dict[str, JsonScalar] = {}
    for key, value in trusted_facts.items():
        if not isinstance(key, str) or not key:
            raise KnowledgeValidationError("trusted fact names must be non-empty strings")
        if key in _RESERVED_RULE_FACT_KEYS:
            raise KnowledgeValidationError(
                "trusted facts may not override reserved fingerprint fields"
            )
        raw_value: Any = value
        if isinstance(raw_value, (dict, list, tuple, set, bytes, bytearray)) or callable(raw_value):
            raise KnowledgeValidationError("trusted facts must be scalar values")
        clean[key] = cast(JsonScalar, raw_value)
    return clean


def rule_trusted_facts(context: MatchContext) -> dict[str, JsonScalar]:
    """Rule-authoritative facts: trusted context/provider only, never observation facts."""
    facts: dict[str, JsonScalar] = {
        "profile_version": context.profile_version,
        "locale": context.locale,
        "account_scope": (
            context.account_scope if context.account_scope is not None else context.scope.account
        ),
        "scope_hash": scope_hash(context.scope),
    }
    if context.origin is not None:
        facts["origin"] = context.origin
    if context.bundle_id is not None:
        facts["bundle_id"] = context.bundle_id
    if context.app_build is not None:
        facts["app_build"] = context.app_build
    if context.screen is not None:
        facts["screen"] = context.screen
    facts.update(_validate_trusted_facts(context.trusted_facts))
    return facts


def observation_evidence_facts(
    context: MatchContext, observation: Observation
) -> dict[str, JsonScalar]:
    """Observation evidence for map checks/destinations, separated from rule facts."""
    _validate_trusted_facts(context.trusted_facts)
    facts: dict[str, JsonScalar] = {}
    for key, value in observation.facts.items():
        if key in _RESERVED_RULE_FACT_KEYS and key != "screen":
            continue
        raw_value: Any = value
        if isinstance(raw_value, (dict, list, tuple, set, bytes, bytearray)) or callable(raw_value):
            continue
        facts[key] = cast(JsonScalar, raw_value)
    for key, value in context.trusted_facts.items():
        if key in _RESERVED_RULE_FACT_KEYS:
            continue
        raw_value = value
        if isinstance(raw_value, (dict, list, tuple, set, bytes, bytearray)) or callable(raw_value):
            continue
        facts[key] = cast(JsonScalar, raw_value)
    return facts


def effective_trusted_facts(
    context: MatchContext, observation: Observation | None = None
) -> dict[str, JsonScalar]:
    """Compatibility name for rule-authoritative facts; observation facts are ignored."""
    del observation
    return rule_trusted_facts(context)


def _screen_ancestor_matches(anchor: Anchor, node: Node, facts: Mapping[str, Any]) -> bool:
    if anchor.ancestor is None:
        return True
    candidates = (
        facts.get(f"ancestor:{anchor.id}"),
        facts.get(f"ancestor:{node.ref}"),
    )
    return any(value == anchor.ancestor for value in candidates)


def match_anchor(
    anchor: Anchor,
    observation: Observation,
    facts: Mapping[str, Any],
    *,
    grant: Grant | None = None,
) -> AnchorBinding:
    """Resolve one semantic anchor exactly once or raise a typed precondition error."""
    if anchor.operation is not None:
        if grant is not None and not grant.allows_operation(anchor.operation):
            raise KnowledgeMatchError(
                f"operation anchor {anchor.id!r} is not granted",
                reason="operation_not_granted",
            )
        if grant is None:
            # Without a grant we still require a reviewed operation name; the
            # caller's task allowlist/policy intersection handles the rest.
            pass
        return AnchorBinding(anchor=anchor, node=None, operation=anchor.operation)
    assert anchor.role is not None and anchor.name is not None
    matches = [
        node for node in observation.nodes if node.role == anchor.role and node.label == anchor.name
    ]
    if not matches:
        raise KnowledgeMatchError(
            f"required anchor {anchor.id!r} is missing",
            reason="missing_anchor",
        )
    if len(matches) > 1:
        raise KnowledgeMatchError(
            f"required anchor {anchor.id!r} is duplicated",
            reason="duplicate_anchor",
        )
    node = matches[0]
    if not node.visible:
        raise KnowledgeMatchError(
            f"required anchor {anchor.id!r} is not visible",
            reason="hidden_anchor",
        )
    if not node.enabled:
        raise KnowledgeMatchError(
            f"required anchor {anchor.id!r} is disabled",
            reason="disabled_anchor",
        )
    if not _screen_ancestor_matches(anchor, node, facts):
        raise KnowledgeMatchError(
            f"required anchor {anchor.id!r} ancestor does not match",
            reason="ancestor_mismatch",
        )
    return AnchorBinding(anchor=anchor, node=node, operation=None)


def _select_screen(
    map_doc: MapDocument,
    observation: Observation,
    facts: Mapping[str, Any],
    *,
    screen_id: str | None,
    grant: Grant | None,
) -> Screen:
    if screen_id is not None:
        for screen in map_doc.screens:
            if screen.id == screen_id:
                return screen
        raise KnowledgeMatchError("requested screen is not defined", reason="unknown_screen")
    likely: list[Screen] = []
    for screen in map_doc.screens:
        try:
            for anchor in screen.anchors:
                match_anchor(anchor, observation, facts, grant=grant)
        except KnowledgeMatchError:
            continue
        likely.append(screen)
    if len(likely) == 1:
        return likely[0]
    if not likely:
        raise KnowledgeMatchError(
            "observation does not satisfy any map entry screen",
            reason="entry_not_matched",
        )
    raise KnowledgeMatchError("observation matches more than one screen", reason="ambiguous_screen")


def match_screen(
    map_doc: MapDocument,
    observation: Observation,
    *,
    screen_id: str | None = None,
    facts: Mapping[str, Any] | None = None,
    grant: Grant | None = None,
) -> ScreenMatch:
    """Match every required anchor on the current screen; missing/duplicate invalidate."""
    actual_facts: Mapping[str, Any] = facts if facts is not None else observation.facts
    explicit = screen_id
    if explicit is None:
        raw_screen = actual_facts.get("screen")
        if isinstance(raw_screen, str):
            explicit = raw_screen
    screen = _select_screen(
        map_doc,
        observation,
        actual_facts,
        screen_id=explicit,
        grant=grant,
    )
    bindings: dict[str, AnchorBinding] = {}
    for anchor in screen.anchors:
        bindings[anchor.id] = match_anchor(anchor, observation, actual_facts, grant=grant)
    return ScreenMatch(screen=screen, anchors=bindings, facts=actual_facts)


def _fingerprint_mismatch(
    bundle: LoadedBundle,
    task: Task,
    observation: Observation,
    context: MatchContext,
) -> str | None:
    fp = bundle.map.fingerprint
    if context.profile_version != fp.profile_version:
        return "profile_version_mismatch"
    profile_name = context.profile_version.split("@", 1)[0]
    if profile_name != task.profile:
        return "task_profile_mismatch"
    if fp.origin is not None:
        if fp.origin == "$scope_origin":
            if (bundle.app, fp.profile_version) not in _TRUSTED_SCOPE_ORIGIN_BINDINGS:
                return "origin_binding_not_reviewed"
            if context.origin is None or context.bundle_id is not None:
                return "origin_mismatch"
            normalized = _normalize_http_origin(context.origin)
            scope_origins = {
                item
                for item in (_normalize_http_origin(raw) for raw in context.scope.origins)
                if item is not None
            }
            if normalized is None or normalized != context.origin.strip():
                return "origin_mismatch"
            parsed = urlsplit(normalized)
            if parsed.scheme != "http" or parsed.hostname != "127.0.0.1":
                return "origin_mismatch"
            if normalized not in scope_origins:
                return "origin_not_scope_bound"
        elif context.origin != fp.origin or context.bundle_id is not None:
            return "origin_mismatch"
    else:
        if context.bundle_id != fp.bundle_id or context.origin is not None:
            return "bundle_id_mismatch"
    expected_account = context.scope.account if fp.account_scope == "$scope" else fp.account_scope
    if expected_account != context.scope.account:
        return "account_scope_mismatch"
    effective_account = (
        context.account_scope if context.account_scope is not None else context.scope.account
    )
    if effective_account != expected_account:
        return "account_scope_mismatch"
    if context.locale != fp.locale:
        return "locale_mismatch"
    if context.app_build != fp.app_build:
        return "app_build_mismatch"
    return None


def _slot_types_match(task: Task, bundle: LoadedBundle) -> bool:
    for name, kind_text in bundle.skill.inputs.items():
        slot = task.slots.get(name)
        if slot is None:
            return False
        expected = _SLOT_KIND_MAP.get(kind_text)
        if expected is None or slot.kind != expected:
            return False
        if slot.kind == SlotKind.SECRET_REF:
            return False
    return True


def _destination_origins_match(task: Task, bundle: LoadedBundle) -> bool:
    anchors = {anchor.id: anchor for screen in bundle.map.screens for anchor in screen.anchors}
    for step in bundle.skill.steps:
        if step.op != "invoke":
            continue
        anchor = anchors.get(step.anchor)
        if anchor is None or anchor.operation is None:
            return False
        for arg_name, slot_name in step.bind.items():
            if arg_name.lower() in _DESTINATION_ARG_NAMES:
                slot = task.slots.get(slot_name)
                if slot is None or slot.origin != SlotOrigin.USER:
                    return False
    return True


def _operation_allowlist_match(task: Task, bundle: LoadedBundle) -> bool:
    anchors = {anchor.id: anchor for screen in bundle.map.screens for anchor in screen.anchors}
    for step in bundle.skill.steps:
        if step.op != "invoke":
            continue
        anchor = anchors.get(step.anchor)
        if anchor is None or anchor.operation is None:
            return False
        if task.allow and anchor.operation not in task.allow:
            return False
    return True


def _entry_match(
    bundle: LoadedBundle,
    observation: Observation,
    context: MatchContext,
    facts: Mapping[str, Any],
) -> ScreenMatch:
    grant = context.grant
    screen = match_screen(
        bundle.map,
        observation,
        screen_id=None,
        facts=facts,
        grant=grant,
    )
    if screen.screen.id != bundle.skill.entry:
        raise KnowledgeMatchError("current screen is not the skill entry", reason="entry_mismatch")
    if not screen.screen.entry:
        raise KnowledgeMatchError(
            "skill entry screen is not the map entry", reason="entry_mismatch"
        )
    required = set(bundle.map.fingerprint.required_anchors)
    if set(screen.anchors) != required:
        raise KnowledgeMatchError("required anchor set mismatch", reason="anchor_set_mismatch")
    return screen


class KnowledgeMatcher:
    """Scoped matcher over the verified local registry."""

    def __init__(
        self,
        registry: KnowledgeRegistry,
        *,
        scope: Scope,
        context: MatchContext | None = None,
    ) -> None:
        if not isinstance(registry, KnowledgeRegistry):
            raise KnowledgeValidationError("matcher requires a KnowledgeRegistry")
        if not isinstance(scope, Scope):
            raise KnowledgeScopeError("matcher requires a validated Scope")
        if context is not None:
            if not isinstance(context, MatchContext):
                raise KnowledgeValidationError("context must be a MatchContext")
            if context.scope.id != scope.id or context.scope.account != scope.account:
                raise KnowledgeScopeError("matcher context scope differs from matcher scope")
        self.registry = registry
        self.scope = scope
        self.context = context

    def _resolve_context(self, context: MatchContext | None) -> MatchContext:
        chosen = context if context is not None else self.context
        if chosen is None:
            raise KnowledgeValidationError("matching requires a trusted MatchContext")
        if not isinstance(chosen, MatchContext):
            raise KnowledgeValidationError("context must be a MatchContext")
        if chosen.scope.id != self.scope.id or chosen.scope.account != self.scope.account:
            raise KnowledgeScopeError("match context belongs to another scope")
        if scope_hash(chosen.scope) != scope_hash(self.scope):
            raise KnowledgeScopeError("match context scope binding differs")
        if chosen.grant is not None:
            grant = chosen.grant
            if grant.revoked or grant.denied:
                return chosen
            if grant.account_scope is not None and grant.account_scope != chosen.scope.account:
                raise KnowledgeScopeError("grant account scope differs from active scope")
        return chosen

    def _evaluate_candidate(
        self,
        bundle: LoadedBundle,
        task: Task,
        observation: Observation,
        context: MatchContext,
        evidence: Mapping[str, Any],
        rules_facts: Mapping[str, Any],
    ) -> Candidate | None:
        grant = context.grant
        if grant is not None:
            if grant.revoked or grant.denied:
                return None
            if grant.profile is not None and grant.profile != task.profile:
                return None
            if grant.account_scope is not None and grant.account_scope != self.scope.account:
                return None
            if not grant.allows_skill(bundle.name):
                return None
        if _fingerprint_mismatch(bundle, task, observation, context) is not None:
            return None
        if not _slot_types_match(task, bundle):
            return None
        if not _operation_allowlist_match(task, bundle):
            return None
        if not _destination_origins_match(task, bundle):
            return None
        try:
            _entry_match(bundle, observation, context, evidence)
        except KnowledgeMatchError:
            return None
        rule_eval = evaluate_rules(
            bundle.rules,
            scope_hash=bundle.scope_hash,
            trusted_facts=rules_facts,
            now_utc=context.now_utc,
            map_checks=bundle.map.checks,
        )
        if not rule_eval.allowed:
            return None
        return Candidate(
            digest=bundle.digest,
            name=bundle.name,
            version=bundle.version,
            app=bundle.app,
            scope_hash=bundle.scope_hash,
            entry=bundle.skill.entry,
            description=(
                f"{bundle.name} v{bundle.version} ({len(bundle.skill.steps)} reviewed step(s), "
                f"entry {bundle.skill.entry})"
            ),
            requires_confirmation=rule_eval.requires_confirmation,
            additional_checks=rule_eval.additional_checks,
        )

    def match(
        self,
        task: Task,
        observation: Observation,
        *,
        context: MatchContext | None = None,
        app: str | None = None,
    ) -> list[Candidate]:
        if not isinstance(task, Task):
            raise KnowledgeValidationError("match requires a validated Task")
        if not isinstance(observation, Observation):
            raise KnowledgeValidationError("match requires a validated Observation")
        if task.scope_id != self.scope.id or observation.scope_id != self.scope.id:
            raise KnowledgeScopeError("task/observation/scope identifiers differ")
        chosen = self._resolve_context(context)
        evidence = observation_evidence_facts(chosen, observation)
        rules_facts = rule_trusted_facts(chosen)
        bundles = self.registry.active_bundles(self.scope, app=app)
        candidates: list[Candidate] = []
        for bundle in bundles:
            candidate = self._evaluate_candidate(
                bundle, task, observation, chosen, evidence, rules_facts
            )
            if candidate is not None:
                candidates.append(candidate)
        candidates.sort(key=lambda item: (item.name, -item.version, item.digest))
        return candidates

    def offer(
        self,
        task: Task,
        observation: Observation,
        *,
        context: MatchContext | None = None,
        app: str | None = None,
        limit: int = 3,
    ) -> list[Candidate]:
        if type(limit) is not int or not (1 <= limit <= 3):
            raise KnowledgeValidationError("natural-language offer limit must be 1..3")
        return self.match(task, observation, context=context, app=app)[:limit]

    def require_unique(
        self,
        task: Task,
        observation: Observation,
        *,
        command: ExplicitSkillCommand,
        context: MatchContext | None = None,
    ) -> Candidate:
        if not isinstance(command, ExplicitSkillCommand):
            raise KnowledgePermissionError(
                "direct skill invocation requires an explicit local command"
            )
        if command.task_id != task.id or command.scope_id != self.scope.id:
            raise KnowledgePermissionError("explicit command belongs to another task or scope")
        candidates = self.match(task, observation, context=context)
        filtered = [
            candidate
            for candidate in candidates
            if candidate.name == command.skill_name
            and (command.digest is None or candidate.digest == command.digest)
        ]
        if not filtered:
            raise KnowledgeMatchError(
                "no compatible skill matches the explicit command", reason="no_match"
            )
        if len(filtered) > 1:
            raise KnowledgeMatchError(
                "more than one compatible skill matches the explicit command",
                reason="ambiguous_match",
            )
        return filtered[0]


def match(
    task: Task,
    observation: Observation,
    *,
    matcher: KnowledgeMatcher | None = None,
    registry: KnowledgeRegistry | None = None,
    scope: Scope | None = None,
    context: MatchContext | None = None,
    app: str | None = None,
) -> list[Candidate]:
    """Module-level match helper accepting a configured matcher or registry/scope."""
    actual = matcher
    if actual is None:
        if registry is None or scope is None:
            raise KnowledgeValidationError("match requires a matcher or registry and scope")
        actual = KnowledgeMatcher(registry, scope=scope, context=context)
    return actual.match(task, observation, context=context, app=app)
