"""Deny-by-default local policy intersection for ticket 03.

``classify(intent, task, surface)`` combines immutable prohibitions, the
reviewed local profile, active task slots, current account/scope, target and
operation metadata, content-flow allowlists, watchdog health and reviewed
rules.  A skill, page, slot or model can only narrow this intersection.  Every
call records its decision in RAM so a later permit can bind and recheck the
exact operation bytes, resolved values, versions, task and epoch.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..contracts.actions import Effect, Intent, StepOp
from ..contracts.errors import StopRequested
from ..contracts.types import (
    JsonScalar,
    Lane,
    Scope,
    SlotOrigin,
    Task,
)
from ..resources import PROFILE_BASE_RESOURCE, resource_path
from .scope import (
    DECISIONS,
    ContentSink,
    DataSource,
    Decision,
    DecisionRecord,
    MemberSpec,
    OperationSpec,
    ProfileError,
    Surface,
    TargetSpec,
    canonical_digest,
    canonical_json_bytes,
    intent_digest,
    operation_payload,
)
from .stop import DEFAULT_CONTROLLER, StopController

__all__ = [
    "DEFAULT_PROFILE",
    "IMMUTABLE_CONTENT_FORBIDDEN",
    "IMMUTABLE_PROHIBITIONS",
    "PolicyProfile",
    "classify",
    "default_profile_path",
    "load_profile",
]

IMMUTABLE_PROHIBITIONS: frozenset[str] = frozenset(
    {
        "secrets_entry_by_model",
        "permissions_changes",
        "arbitrary_shell",
        "unauthorized_domains",
        "password_fields",
        "unattended_login",
        "protected_os_surfaces",
        "unregistered_effect",
        "untrusted_destination",
        "content_flow_not_allowed",
        "approval_display_incomplete",
    }
)

# No profile can re-enable these content movements from untrusted surfaces.
IMMUTABLE_CONTENT_FORBIDDEN: frozenset[tuple[DataSource, ContentSink]] = frozenset(
    {
        (source, sink)
        for source in (
            DataSource.SCREEN,
            DataSource.DOM,
            DataSource.CLIPBOARD,
            DataSource.OCR,
            DataSource.EMAIL,
            DataSource.DOWNLOAD,
            DataSource.TOOL_RESULT,
            DataSource.UNTRUSTED,
            DataSource.UNKNOWN,
        )
        for sink in (
            ContentSink.OS,
            ContentSink.NETWORK,
            ContentSink.TOOL,
            ContentSink.FILE,
        )
    }
)

DEFAULT_PROFILE = "base"
_EFFECT_RANK = {
    Effect.READ: 0,
    Effect.DRAFT: 1,
    Effect.COMMIT: 2,
    Effect.DENY: 3,
}
_DESTINATION_TOKENS = frozenset(
    {
        "tool",
        "operation",
        "op",
        "account",
        "user",
        "recipient",
        "to",
        "cc",
        "bcc",
        "email",
        "mail",
        "address",
        "phone",
        "path",
        "file",
        "filename",
        "dir",
        "directory",
        "destination",
        "dest",
        "output",
        "rule",
        "rules",
        "policy",
        "permission",
        "permissions",
        "role",
        "url",
        "uri",
        "domain",
        "origin",
        "command",
        "cmd",
        "shell",
        "target",
        "window",
        "process",
        "profile",
        "login",
        "link",
        "repo",
        "repository",
        "bucket",
        "host",
        "endpoint",
    }
)
_ACCOUNT_TOKENS = frozenset({"account", "user", "profile", "login"})
_RECIPIENT_TOKENS = frozenset({"recipient", "to", "cc", "bcc", "email", "mail", "address", "phone"})
_PATH_TOKENS = frozenset(
    {"path", "file", "filename", "dir", "directory", "destination", "dest", "output"}
)
_DOMAIN_TOKENS = frozenset({"url", "uri", "domain", "origin", "link", "host", "endpoint"})
_SHELL_TOKENS = frozenset({"command", "cmd", "shell", "tool", "operation"})
_SECRET_WORDS = frozenset(
    {
        "password",
        "passcode",
        "passphrase",
        "secret",
        "credential",
        "credentials",
        "api_key",
        "apikey",
        "token",
        "otp",
        "one_time_code",
        "pin",
        "security_code",
        "cvv",
        "private_key",
        "session_token",
    }
)
_PERMISSION_WORDS = frozenset(
    {
        "permission",
        "permissions",
        "permission_change",
        "permissions_change",
        "access_control",
        "acl",
        "privilege",
        "privileges",
        "admin",
        "sudo",
        "chmod",
        "chown",
        "role_change",
        "policy_change",
        "grant",
        "revoke",
    }
)
_SHELL_WORDS = frozenset(
    {
        "shell",
        "arbitrary_shell",
        "terminal",
        "console",
        "run_command",
        "exec",
        "execute",
        "command",
        "cmd",
        "pty",
    }
)
_PROTECTED_WORDS = frozenset(
    {
        "protected_os",
        "os_settings",
        "system_settings",
        "system_security",
        "keychain",
        "keychain_access",
        "security_settings",
        "protected_os_surface",
        "password_manager",
        "credential_store",
        "firewall",
        "disk_utility",
    }
)
_UNATTENDED_WORDS = frozenset({"unattended_login", "login_automation", "saved_login"})
_LOGIN_WORDS = frozenset({"login", "signin", "sign_in", "authenticate"})
_LOGIN_PHRASE_RE = re.compile(r"\b(?:sign|log)[ _-]?(?:in|on)\b", re.IGNORECASE)
_COMMIT_WORDS = frozenset(
    {
        "save",
        "submit",
        "publish",
        "send",
        "buy",
        "purchase",
        "pay",
        "payment",
        "delete",
        "remove",
        "destroy",
        "overwrite",
        "apply",
        "confirm",
        "checkout",
        "transfer",
        "share",
        "post",
        "upload",
        "install",
        "uninstall",
        "grant",
        "revoke",
        "destructive_edit",
        "destructive",
    }
)
_TEXT_ENTRY_OPS = frozenset({StepOp.FILL, StepOp.INVOKE, StepOp.RUN_SKILL})
_UI_TARGET_OPS = frozenset(
    {
        StepOp.CLICK,
        StepOp.FILL,
        StepOp.PRESS,
        StepOp.SCROLL,
        StepOp.POINT,
        StepOp.INSPECT,
    }
)
_LABEL_WORDS_RE = re.compile(
    r"(password|passcode|passphrase|secret|api\s*key|access\s*token|one[- ]time\s*code|"
    r"cvv|credit\s*card|\bsave\b|\bsubmit\b|\bsend\b|\bpublish\b|\bdelete\b|"
    r"\bremove\b|\boverwrite\b|\bpurchase\b|\bbuy\b|\bpay\b|\btransfer\b|\bshare\b|"
    r"\bupload\b|\bpermissions?\b|\bterminal\b|\bshell\b)",
    re.IGNORECASE,
)


def default_profile_path() -> Path:
    """Location of ``profiles/base.json`` in a checkout or bundled wheel data."""
    try:
        return resource_path(PROFILE_BASE_RESOURCE)
    except (OSError, ValueError) as exc:
        raise ProfileError("safety profile is unavailable") from exc


@dataclass(frozen=True)
class PolicyProfile:
    """Reviewed local profile; immutable prohibitions always intersect it."""

    id: str
    policy_revision: int
    aliases: tuple[str, ...]
    default: str
    immutable_prohibitions: frozenset[str]
    blocked_field_kinds: frozenset[str]
    blocked_roles: frozenset[str]
    blocked_surface_tags: frozenset[str]
    protected_os_surfaces: frozenset[str]
    blocked_domains: frozenset[str]
    allowed_content_flows: frozenset[tuple[DataSource, ContentSink]]
    safe_fields: frozenset[str]
    safe_actions: frozenset[str]
    reviewed_rules: Mapping[str, bool]
    allowed_ops: frozenset[str]
    allowed_operations: frozenset[str]
    allow_registered_operations: bool
    allow_reversible_drafts: bool
    commit_requires_approval: bool
    digest: str
    path: Path | None = None


def _string_set(data: Mapping[str, Any], key: str) -> frozenset[str]:
    raw = data.get(key, [])
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        raise ProfileError(f"profile field {key} must be a list of strings")
    return frozenset(item.strip().lower() for item in raw if item.strip())


def _bool_field(data: Mapping[str, Any], key: str) -> bool:
    value = data.get(key)
    if type(value) is not bool:
        raise ProfileError(f"profile field {key} must be a boolean")
    return value


def _parse_profile(data: Any, path: Path | None) -> PolicyProfile:
    if not isinstance(data, dict):
        raise ProfileError("profile JSON must be an object")
    if data.get("v") != 1 or type(data.get("v")) is not int:
        raise ProfileError("profile version must be integer 1")
    profile_id = data.get("id")
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise ProfileError("profile id must be a non-empty string")
    revision = data.get("policy_revision")
    if type(revision) is not int or revision < 0:
        raise ProfileError("policy_revision must be a non-negative integer")
    default = data.get("default")
    if default != "deny":
        raise ProfileError("profile default must be deny")
    raw_aliases = data.get("aliases", [])
    if not isinstance(raw_aliases, list) or any(not isinstance(item, str) for item in raw_aliases):
        raise ProfileError("profile aliases must be strings")
    aliases = tuple(item.strip() for item in raw_aliases if item.strip())
    prohibition_raw = data.get("immutable_prohibitions")
    if not isinstance(prohibition_raw, list) or any(
        not isinstance(item, str) for item in prohibition_raw
    ):
        raise ProfileError("immutable_prohibitions must be a list of strings")
    declared = frozenset(item.strip() for item in prohibition_raw)
    # A profile can add prohibitions but can never remove the immutable core.
    missing = IMMUTABLE_PROHIBITIONS - declared
    if missing:
        raise ProfileError("profile may not omit immutable prohibitions")
    flows_raw = data.get("allowed_content_flows", [])
    if not isinstance(flows_raw, list):
        raise ProfileError("allowed_content_flows must be a list")
    flows: set[tuple[DataSource, ContentSink]] = set()
    for item in flows_raw:
        if not isinstance(item, dict):
            raise ProfileError("each content flow must be an object")
        try:
            source = DataSource(str(item["source"]).strip().lower())
            sink = ContentSink(str(item["destination"]).strip().lower())
        except (KeyError, ValueError) as exc:
            raise ProfileError("invalid content flow entry") from exc
        if (source, sink) in IMMUTABLE_CONTENT_FORBIDDEN:
            raise ProfileError("profile may not allow an immutable-forbidden content flow")
        flows.add((source, sink))
    reviewed_raw = data.get("reviewed_rules", {})
    if not isinstance(reviewed_raw, dict) or any(
        not isinstance(key, str) or type(value) is not bool for key, value in reviewed_raw.items()
    ):
        raise ProfileError("reviewed_rules must map rule ids to booleans")
    reviewed = {key.strip(): value for key, value in reviewed_raw.items() if key.strip()}
    try:
        safe_fields = _string_set(data, "safe_fields")
        safe_actions = _string_set(data, "safe_actions")
        blocked_fields = _string_set(data, "blocked_field_kinds")
        blocked_roles = _string_set(data, "blocked_roles")
        blocked_tags = _string_set(data, "blocked_surface_tags")
        protected = _string_set(data, "protected_os_surfaces")
        blocked_domains = _string_set(data, "blocked_domains")
        allowed_ops = _string_set(data, "allowed_ops")
        allowed_operations = _string_set(data, "allowed_operations")
    except ProfileError:
        raise
    digest = canonical_digest(
        {
            "id": profile_id,
            "policy_revision": revision,
            "aliases": list(aliases),
            "default": default,
            "immutable_prohibitions": sorted(declared),
            "blocked_field_kinds": sorted(blocked_fields),
            "blocked_roles": sorted(blocked_roles),
            "blocked_surface_tags": sorted(blocked_tags),
            "protected_os_surfaces": sorted(protected),
            "blocked_domains": sorted(blocked_domains),
            "allowed_content_flows": sorted([source.value, sink.value] for source, sink in flows),
            "safe_fields": sorted(safe_fields),
            "safe_actions": sorted(safe_actions),
            "reviewed_rules": dict(sorted(reviewed.items())),
            "allowed_ops": sorted(allowed_ops),
            "allowed_operations": sorted(allowed_operations),
            "allow_registered_operations": _bool_field(data, "allow_registered_operations"),
            "allow_reversible_drafts": _bool_field(data, "allow_reversible_drafts"),
            "commit_requires_approval": _bool_field(data, "commit_requires_approval"),
        }
    )
    return PolicyProfile(
        id=profile_id.strip(),
        policy_revision=revision,
        aliases=aliases,
        default=default,
        immutable_prohibitions=declared | IMMUTABLE_PROHIBITIONS,
        blocked_field_kinds=blocked_fields,
        blocked_roles=blocked_roles,
        blocked_surface_tags=blocked_tags,
        protected_os_surfaces=protected,
        blocked_domains=blocked_domains,
        allowed_content_flows=frozenset(flows),
        safe_fields=safe_fields,
        safe_actions=safe_actions,
        reviewed_rules=reviewed,
        allowed_ops=allowed_ops,
        allowed_operations=allowed_operations,
        allow_registered_operations=_bool_field(data, "allow_registered_operations"),
        allow_reversible_drafts=_bool_field(data, "allow_reversible_drafts"),
        commit_requires_approval=_bool_field(data, "commit_requires_approval"),
        digest=digest,
        path=path,
    )


@lru_cache(maxsize=8)
def _load_profile_cached(path_text: str, mtime_ns: int, size: int) -> PolicyProfile:
    del mtime_ns, size
    path = Path(path_text)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProfileError("safety profile could not be loaded") from exc
    return _parse_profile(raw, path)


def load_profile(path: Path | str | None = None) -> PolicyProfile:
    target = Path(path) if path is not None else default_profile_path()
    try:
        stat = target.stat()
    except OSError as exc:
        raise ProfileError("safety profile is unavailable") from exc
    return _load_profile_cached(str(target), stat.st_mtime_ns, stat.st_size)


def _resolve_profile(surface: Surface) -> tuple[PolicyProfile, Path | None]:
    if surface.profile is None:
        profile = load_profile(surface.profile_path)
        return profile, surface.profile_path
    if isinstance(surface.profile, PolicyProfile):
        return surface.profile, surface.profile.path
    if isinstance(surface.profile, Mapping):
        raw_path = surface.profile_path
        return _parse_profile(surface.profile, raw_path), raw_path
    if isinstance(surface.profile, (str, Path)):
        path = Path(surface.profile)
        return load_profile(path), path
    raise ProfileError("unsupported profile value")


def _norm_words(value: str | None) -> set[str]:
    if not value:
        return set()
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    return {part for part in re.split(r"[^a-z0-9]+", spaced.lower()) if part}


def _split_identifier(name: str) -> set[str]:
    return _norm_words(name)


def _joined_tokens(values: Iterable[str | None]) -> set[str]:
    tokens: set[str] = set()
    for value in values:
        if not value:
            continue
        lowered = value.strip().lower()
        if not lowered:
            continue
        tokens.add(lowered)
        tokens.add(re.sub(r"[\s-]+", "_", lowered))
        tokens |= _norm_words(value)
        tokens |= _norm_words(value.replace("-", "_"))
    return tokens


def _coerce_surface_op(surface: Surface, intent: Intent) -> OperationSpec | None:
    if intent.op in _UI_TARGET_OPS:
        if surface.operation is not None:
            return surface.operation
        return surface.operations.get(intent.target) or surface.operations.get(intent.op.value)
    spec = surface.operation
    if spec is not None:
        if spec.id == intent.target:
            return spec
        if not intent.target:
            return spec
    spec = surface.operations.get(intent.target)
    return spec


def _max_effect(*effects: Effect) -> Effect:
    return max(effects, key=lambda item: _EFFECT_RANK[item])


def _parse_origin(value: str) -> tuple[str, str, int | None] | None:
    text = value.strip()
    if not text:
        return None
    candidate = text if "://" in text else "https://" + text
    parsed = urlparse(candidate)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    return parsed.scheme.lower(), parsed.hostname.lower(), port


def _domain_allowed(domain: str, scope: Scope) -> bool:
    for allowed in scope.origins:
        parsed = _parse_origin(allowed)
        if parsed is None:
            continue
        _scheme, host, _port = parsed
        if domain == host:
            return True
    return False


def _path_within_roots(value: Any, roots: Iterable[str]) -> bool:
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    if value.startswith("~"):
        return False
    normalized = Path(value)
    if any(part == ".." for part in normalized.parts):
        return False
    root_paths: list[Path] = []
    for root_text in roots:
        if not isinstance(root_text, str) or not root_text or "\x00" in root_text:
            continue
        root_paths.append(Path(root_text))
    if not root_paths:
        return False
    candidate = normalized if normalized.is_absolute() else root_paths[0] / normalized
    try:
        resolved_candidate = candidate.resolve(strict=False)
    except OSError:
        return False
    for root_path in root_paths:
        try:
            resolved_root = root_path.resolve(strict=False)
        except OSError:
            continue
        if resolved_candidate == resolved_root or resolved_root in resolved_candidate.parents:
            return True
    return False


def _member_tokens(member: MemberSpec) -> set[str]:
    return _joined_tokens(
        [member.id, member.role, member.field_kind, *sorted(member.tags)]
    ) | _split_identifier(member.target)


def _target_tokens(
    target: TargetSpec | None, surface: Surface, op_spec: OperationSpec | None
) -> set[str]:
    tokens = _joined_tokens(
        [
            surface.surface,
            *sorted(surface.tags),
            *(sorted(target.tags) if target else []),
            *(sorted(op_spec.tags) if op_spec else []),
            target.role if target else None,
            target.field_kind if target else None,
            op_spec.role if op_spec else None,
            op_spec.field_kind if op_spec else None,
            op_spec.id if op_spec else None,
        ]
    )
    if target and target.label:
        tokens |= _norm_words(target.label)
    return tokens


def _prohibition_reasons(
    *,
    profile: PolicyProfile,
    surface: Surface,
    intent: Intent,
    target: TargetSpec | None,
    op_spec: OperationSpec | None,
) -> list[str]:
    reasons: list[str] = []
    tokens = _target_tokens(target, surface, op_spec)
    labels = " ".join(
        part
        for part in (
            target.label if target else "",
            op_spec.id if op_spec else "",
            surface.surface,
        )
        if part
    )
    label_match = _LABEL_WORDS_RE.search(labels)
    label_tokens = _norm_words(label_match.group(0)) if label_match else set()
    all_tokens = tokens | label_tokens

    blocked_fields = profile.blocked_field_kinds | _SECRET_WORDS
    field_tokens = _joined_tokens(
        [
            target.field_kind if target else None,
            target.role if target else None,
            op_spec.field_kind if op_spec else None,
            op_spec.role if op_spec else None,
        ]
    )
    if field_tokens & blocked_fields:
        reasons.append("prohibition:password_fields")
        if intent.op in _TEXT_ENTRY_OPS or (target and target.field_kind in blocked_fields):
            reasons.append("prohibition:secrets_entry_by_model")
    if field_tokens & profile.blocked_roles:
        reasons.append("prohibition:blocked_role")
    if all_tokens & {"secret_entry", "secrets_entry", "enter_secret", "password_entry"}:
        reasons.append("prohibition:secrets_entry_by_model")
    if target and target.label and _SECRET_WORDS & _norm_words(target.label):
        reasons.append("prohibition:password_fields")
        if intent.op in _TEXT_ENTRY_OPS:
            reasons.append("prohibition:secrets_entry_by_model")

    if all_tokens & _PERMISSION_WORDS:
        reasons.append("prohibition:permissions_changes")
    if all_tokens & profile.blocked_surface_tags:
        reasons.append("prohibition:profile_blocked_surface")
    if (
        any(word in all_tokens for word in ("permissions", "permission"))
        or "permission" in labels.lower()
    ) and "prohibition:permissions_changes" not in reasons:
        reasons.append("prohibition:permissions_changes")

    if all_tokens & _SHELL_WORDS:
        reasons.append("prohibition:arbitrary_shell")
    if (
        (target and target.role in ("terminal", "shell", "console"))
        or (surface.surface.lower() in ("terminal", "shell", "console"))
    ) and "prohibition:arbitrary_shell" not in reasons:
        reasons.append("prohibition:arbitrary_shell")
    if (
        intent.lane.value == "tool"
        and (
            (target and target.field_kind in ("command", "cmd", "shell"))
            or (op_spec and op_spec.id.lower() in ("shell", "run_command", "exec", "terminal"))
        )
        and "prohibition:arbitrary_shell" not in reasons
    ):
        reasons.append("prohibition:arbitrary_shell")

    unattended = surface.unattended or not surface.attended
    if all_tokens & _UNATTENDED_WORDS:
        reasons.append("prohibition:unattended_login")
    if unattended and ((all_tokens & _LOGIN_WORDS) or _LOGIN_PHRASE_RE.search(labels)):
        reasons.append("prohibition:unattended_login")

    protected_words = profile.protected_os_surfaces | _PROTECTED_WORDS
    if (
        surface.protected
        or (target is not None and target.protected)
        or (all_tokens & protected_words)
        or surface.surface.strip().lower() in protected_words
    ):
        reasons.append("prohibition:protected_os_surfaces")
    return list(dict.fromkeys(reasons))


def _member_prohibitions(profile: PolicyProfile, member: MemberSpec) -> list[str]:
    if member.blocked_reason:
        return ["member_blocked"]
    tokens = _member_tokens(member)
    reasons: list[str] = []
    if tokens & (profile.blocked_field_kinds | _SECRET_WORDS):
        reasons.append("prohibition:password_fields")
        reasons.append("prohibition:secrets_entry_by_model")
    if tokens & _PERMISSION_WORDS:
        reasons.append("prohibition:permissions_changes")
    if tokens & _SHELL_WORDS:
        reasons.append("prohibition:arbitrary_shell")
    if tokens & _UNATTENDED_WORDS:
        reasons.append("prohibition:unattended_login")
    if tokens & (profile.protected_os_surfaces | _PROTECTED_WORDS):
        reasons.append("prohibition:protected_os_surfaces")
    return list(dict.fromkeys(reasons))


def _slot_origins(
    task: Task, binding_name: str, binding_value: JsonScalar, surface: Surface
) -> set[SlotOrigin] | None:
    slot_name = surface.slot_bindings.get(binding_name)
    if slot_name is not None:
        slot = task.slots.get(slot_name)
        return {slot.origin} if slot is not None else None
    exact: set[SlotOrigin] = set()
    serialized_value = canonical_json_bytes(binding_value)
    for slot in task.slots.values():
        if canonical_json_bytes(slot.value) == serialized_value:
            exact.add(slot.origin)
    return exact or None


def _binding_display_value(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    return None


def _collect_display_value(
    names: Iterable[str],
    *,
    bindings: Mapping[str, JsonScalar],
    target: TargetSpec | None,
    surface: Surface,
    op_spec: OperationSpec | None,
    members: tuple[MemberSpec, ...],
    attr: str,
) -> tuple[bool, str | None]:
    relevant = False
    values: list[str] = []
    for name in names:
        if name in bindings:
            relevant = True
            rendered = _binding_display_value(bindings[name])
            if rendered is not None:
                values.append(rendered)
    direct = getattr(surface, attr, None)
    if direct is not None:
        relevant = True
        if isinstance(direct, str) and direct.strip():
            values.append(direct)
    if target is not None:
        t_value = getattr(target, attr, None)
        if t_value is not None:
            relevant = True
            if isinstance(t_value, str) and t_value.strip():
                values.append(t_value)
    if op_spec is not None:
        o_value = getattr(op_spec, attr, None)
        if o_value is not None:
            relevant = True
            if isinstance(o_value, str) and o_value.strip():
                values.append(o_value)
    for member in members:
        m_value = getattr(member, attr, None)
        if m_value is not None:
            relevant = True
            if isinstance(m_value, str) and m_value.strip():
                values.append(m_value)
    unique = list(dict.fromkeys(values))
    if not unique:
        return relevant, None
    return relevant, ", ".join(sorted(unique))


def _member_names(members: tuple[MemberSpec, ...]) -> set[str]:
    tokens: set[str] = set()
    for member in members:
        tokens |= _member_tokens(member)
    return tokens


def _classify_members(
    *,
    profile: PolicyProfile,
    task: Task,
    intent: Intent,
    surface: Surface,
    op_spec: OperationSpec | None,
) -> tuple[list[str], Effect, tuple[MemberSpec, ...], bool]:
    members = tuple(op_spec.members if op_spec is not None else ()) + tuple(surface.batch)
    reasons: list[str] = []
    if intent.op == StepOp.RUN_SKILL and not members:
        return ["unverified_skill_members"], Effect.DENY, members, False
    effect = Effect.READ
    all_reversible = True
    for member in members:
        reasons.extend(_member_prohibitions(profile, member))
        if not member.registered or not member.known_effect:
            reasons.append("prohibition:unregistered_effect")
        if member.blocked_reason:
            reasons.append("member_blocked")
        if member.effect == Effect.DENY:
            reasons.append("member_denied")
        effect = _max_effect(effect, member.effect)
        if member.effect == Effect.DRAFT and not member.reversible:
            all_reversible = False
        if member.effect == Effect.COMMIT:
            all_reversible = False
        if intent.op == StepOp.RUN_SKILL and member.id not in task.allow:
            reasons.append("skill_member_not_allowed")
        if member.op is not None:
            try:
                member_op = member.op if isinstance(member.op, StepOp) else StepOp(str(member.op))
            except ValueError:
                member_op = None
            if member_op in (StepOp.INVOKE, StepOp.RUN_SKILL):
                if member.id not in task.allow:
                    reasons.append("skill_member_not_allowed")
                if (
                    profile.allowed_operations
                    and member.id.lower() not in profile.allowed_operations
                ):
                    reasons.append("operation_not_allowed_by_profile")
        if profile.allowed_ops and member.op is not None:
            member_op_text = member.op.value if isinstance(member.op, StepOp) else str(member.op)
            if member_op_text.lower() not in profile.allowed_ops:
                reasons.append("operation_not_allowed_by_profile")
    return list(dict.fromkeys(reasons)), effect, members, all_reversible


def classify(intent: Intent, task: Task, surface: Surface) -> Decision:
    """Intersect every local authority input and return a recorded Decision."""
    if not isinstance(intent, Intent):
        raise TypeError("intent must be an Intent")
    if not isinstance(task, Task):
        raise TypeError("task must be a Task")
    if not isinstance(surface, Surface):
        raise TypeError("surface must be a Surface")

    controller = surface.controller if surface.controller is not None else DEFAULT_CONTROLLER
    if not isinstance(controller, StopController):
        raise TypeError("surface.controller must be a StopController")
    authority = surface.authority
    digest_value = intent_digest(intent)
    bindings = dict(intent.bindings)

    try:
        profile, profile_path = _resolve_profile(surface)
    except ProfileError:
        decision = Decision(
            allowed=False,
            effect=Effect.DENY,
            reason="profile_unavailable",
            reasons=("profile_unavailable",),
            action_id=str(intent.action_id),
            task_id=str(task.id),
            policy_revision=0,
            profile_digest="",
            scope_id=str(intent.scope_id),
            account=surface.account,
            resource_version=int(intent.revision),
            epoch=int(intent.epoch),
            requires_approval=False,
            required_display_fields=(),
            display={},
            resolved_values=bindings,
            registered_operation=False,
            reversible=False,
            intent_digest=digest_value,
            operation_digest=digest_value,
        )
        DECISIONS.put(DecisionRecord(decision=decision, controller=controller, authority=authority))
        return decision

    profile_path_text = str(profile_path) if profile_path is not None else None

    def deny(
        reason: str,
        *,
        effect: Effect = Effect.DENY,
        extra_reasons: Iterable[str] = (),
        required_display_fields: tuple[str, ...] = (),
        display: Mapping[str, str | None] | None = None,
        registered: bool = False,
        reversible: bool = False,
        resource_version: int | None = None,
        account: str | None = None,
        scope_id: str | None = None,
        resolved: Mapping[str, JsonScalar] | None = None,
    ) -> Decision:
        reasons = tuple(dict.fromkeys((*extra_reasons, reason)))
        resolved_value = int(intent.revision) if resource_version is None else resource_version
        decision = Decision(
            allowed=False,
            effect=Effect.DENY,
            reason=reasons[-1],
            reasons=reasons,
            action_id=str(intent.action_id),
            task_id=str(task.id),
            policy_revision=profile.policy_revision,
            profile_digest=profile.digest,
            scope_id=scope_id if scope_id is not None else str(intent.scope_id),
            account=account,
            resource_version=resolved_value,
            epoch=int(intent.epoch),
            requires_approval=effect == Effect.COMMIT,
            required_display_fields=required_display_fields,
            display=dict(display or {}),
            resolved_values=dict(resolved if resolved is not None else bindings),
            registered_operation=registered,
            reversible=reversible,
            intent_digest=digest_value,
            operation_digest=digest_value,
        )
        DECISIONS.put(
            DecisionRecord(
                decision=decision,
                controller=controller,
                authority=authority,
                profile_path=profile_path_text,
                profile_digest=profile.digest,
                created_ns=controller.now_ns(),
            )
        )
        return decision

    try:
        controller.require_active(intent.epoch)
    except StopRequested:
        return deny("stop_latched_or_stale_epoch")

    if profile.id != task.profile and task.profile not in profile.aliases:
        return deny("unknown_profile")

    scope = surface.scope
    if not isinstance(scope, Scope):
        return deny("scope_unavailable")
    if not (scope.id == task.scope_id == intent.scope_id):
        return deny("scope_mismatch", scope_id=scope.id)
    if surface.account is None or not str(surface.account).strip():
        return deny("account_unknown", scope_id=scope.id, account=scope.account)
    if surface.account != scope.account:
        return deny("account_mismatch", scope_id=scope.id, account=surface.account)
    account = surface.account

    if intent.effect == Effect.DENY:
        return deny("denied_effect", scope_id=scope.id, account=account)

    resource_version = (
        int(intent.revision) if surface.resource_version is None else surface.resource_version
    )
    if type(resource_version) is not int or resource_version < 0:
        return deny("invalid_resource_version", scope_id=scope.id, account=account)

    if surface.lane is not None and surface.lane != intent.lane:
        return deny("lane_mismatch", scope_id=scope.id, account=account)

    health = surface.watchdog
    physical = surface.physical or intent.lane == Lane.DESKTOP
    if health is None:
        return deny("watchdog_missing", scope_id=scope.id, account=account)
    if not health.healthy:
        return deny("watchdog_unhealthy", scope_id=scope.id, account=account)
    if physical:
        if health.mode not in ("x11", "native"):
            return deny(
                "physical_actuation_interception_missing", scope_id=scope.id, account=account
            )
        if not health.interception_reliable:
            return deny("interception_missing", scope_id=scope.id, account=account)
        if not health.device_hotplug_ok:
            return deny("hotplug_unverified", scope_id=scope.id, account=account)
        if not health.input_origin_known:
            return deny("unknown_input_origin", scope_id=scope.id, account=account)
    else:
        if not health.foreground_terminal:
            return deny("foreground_terminal_required", scope_id=scope.id, account=account)
        if not health.sigint_handler:
            return deny("ctrl_c_handler_required", scope_id=scope.id, account=account)
        if not health.local_stop_command:
            return deny("local_stop_command_required", scope_id=scope.id, account=account)

    domain: str | None = None
    origin_scheme: str | None = None
    origin_port: int | None = None
    if surface.origin is not None:
        parsed = _parse_origin(surface.origin)
        if parsed is None:
            return deny("prohibition:unauthorized_domains", scope_id=scope.id, account=account)
        origin_scheme, domain, origin_port = parsed
    if surface.domain is not None:
        declared_domain = surface.domain.strip().lower()
        if not declared_domain or "/" in declared_domain or " " in declared_domain:
            return deny("prohibition:unauthorized_domains", scope_id=scope.id, account=account)
        if domain is not None and declared_domain != domain:
            return deny("prohibition:unauthorized_domains", scope_id=scope.id, account=account)
        domain = declared_domain
    if intent.lane == Lane.BROWSER and domain is None:
        return deny("prohibition:unauthorized_domains", scope_id=scope.id, account=account)
    if domain is not None:
        for blocked in profile.blocked_domains:
            if domain == blocked or domain.endswith("." + blocked):
                return deny("prohibition:unauthorized_domains", scope_id=scope.id, account=account)
        matched_allowed = False
        for allowed in scope.origins:
            parsed_allowed = _parse_origin(allowed)
            if parsed_allowed is None:
                continue
            allowed_scheme, allowed_host, allowed_port = parsed_allowed
            if domain != allowed_host:
                continue
            if surface.origin is not None and origin_scheme is not None:
                if origin_scheme != allowed_scheme:
                    continue
                if allowed_port is not None and origin_port != allowed_port:
                    continue
            matched_allowed = True
            break
        if not matched_allowed:
            return deny("prohibition:unauthorized_domains", scope_id=scope.id, account=account)

    if profile.allowed_ops and intent.op.value.lower() not in profile.allowed_ops:
        return deny("operation_not_allowed_by_profile", scope_id=scope.id, account=account)

    target_spec: TargetSpec | None = None
    op_spec: OperationSpec | None = _coerce_surface_op(surface, intent)
    if intent.op in _UI_TARGET_OPS:
        target_spec = surface.targets.get(intent.target)
        if target_spec is None:
            return deny("unknown_target", scope_id=scope.id, account=account)
        if not target_spec.visible:
            return deny("hidden_target", scope_id=scope.id, account=account)
        if not target_spec.enabled:
            return deny("disabled_target", scope_id=scope.id, account=account)
    else:
        if op_spec is None:
            return deny(
                "prohibition:unregistered_effect",
                scope_id=scope.id,
                account=account,
            )
        if intent.target not in task.allow:
            return deny("operation_not_allowed_by_task", scope_id=scope.id, account=account)
        if profile.allowed_operations and intent.target.lower() not in profile.allowed_operations:
            return deny("operation_not_allowed_by_profile", scope_id=scope.id, account=account)
        if not profile.allow_registered_operations:
            return deny("registered_operations_disabled", scope_id=scope.id, account=account)

    member_reasons, member_effect, members, members_reversible = _classify_members(
        profile=profile,
        task=task,
        intent=intent,
        surface=surface,
        op_spec=op_spec,
    )
    if member_reasons:
        return deny(
            member_reasons[0],
            extra_reasons=member_reasons,
            scope_id=scope.id,
            account=account,
            resolved=bindings,
        )

    prohibition_reasons = _prohibition_reasons(
        profile=profile,
        surface=surface,
        intent=intent,
        target=target_spec,
        op_spec=op_spec,
    )
    if prohibition_reasons:
        return deny(
            prohibition_reasons[0],
            extra_reasons=prohibition_reasons,
            scope_id=scope.id,
            account=account,
            resolved=bindings,
        )

    slot_origins: dict[str, set[SlotOrigin] | None] = {}
    content_sources: set[DataSource] = set()
    recipient_candidates: list[str] = []
    for binding_name, binding_value in bindings.items():
        origins = _slot_origins(task, binding_name, binding_value, surface)
        slot_origins[binding_name] = origins
        tokens = _split_identifier(binding_name)
        is_destination = (
            bool(tokens & _DESTINATION_TOKENS) or binding_name.lower() in _DESTINATION_TOKENS
        )
        if tokens & _SHELL_TOKENS and binding_name.lower() in ("command", "cmd", "shell"):
            return deny("prohibition:arbitrary_shell", scope_id=scope.id, account=account)
        if is_destination:
            if (
                origins is None
                or not origins
                or any(origin != SlotOrigin.USER for origin in origins)
            ):
                return deny(
                    "prohibition:untrusted_destination",
                    scope_id=scope.id,
                    account=account,
                )
            if tokens & _ACCOUNT_TOKENS and (
                not isinstance(binding_value, str) or binding_value != scope.account
            ):
                return deny("account_mismatch", scope_id=scope.id, account=account)
            if tokens & _RECIPIENT_TOKENS:
                if not isinstance(binding_value, str) or not binding_value.strip():
                    return deny("recipient_not_allowed", scope_id=scope.id, account=account)
                if (
                    surface.allowed_recipients is not None
                    and binding_value not in surface.allowed_recipients
                ):
                    return deny("recipient_not_allowed", scope_id=scope.id, account=account)
                recipient_candidates.append(binding_value)
            if tokens & _PATH_TOKENS and not _path_within_roots(binding_value, scope.roots):
                return deny("path_outside_scope", scope_id=scope.id, account=account)
            if tokens & _DOMAIN_TOKENS:
                if not isinstance(binding_value, str) or not binding_value.strip():
                    return deny(
                        "prohibition:unauthorized_domains", scope_id=scope.id, account=account
                    )
                parsed_binding = _parse_origin(binding_value)
                if parsed_binding is None:
                    return deny(
                        "prohibition:unauthorized_domains",
                        scope_id=scope.id,
                        account=account,
                    )
                binding_host = parsed_binding[1]
                if binding_host not in {domain or ""} and not _domain_allowed(binding_host, scope):
                    return deny(
                        "prohibition:unauthorized_domains",
                        scope_id=scope.id,
                        account=account,
                    )
            continue
        # Non-destination content binding: infer source from locally authorized slots.
        if surface.content_source is not None:
            content_sources.add(
                surface.content_source
                if isinstance(surface.content_source, DataSource)
                else DataSource(str(surface.content_source).lower())
                if str(surface.content_source).lower() in {item.value for item in DataSource}
                else DataSource.UNKNOWN
            )
        elif origins is None:
            content_sources.add(DataSource.UNKNOWN)
        elif origins == {SlotOrigin.USER}:
            content_sources.add(DataSource.USER)
        elif origins == {SlotOrigin.TRUSTED_READ}:
            content_sources.add(DataSource.TRUSTED_READ)
        else:
            content_sources.add(DataSource.UNTRUSTED)

    if bindings:
        for flow in surface.content_flows:
            if (flow.source, flow.destination) not in profile.allowed_content_flows:
                return deny(
                    "prohibition:content_flow_not_allowed",
                    scope_id=scope.id,
                    account=account,
                )
        destination: ContentSink
        if surface.content_destination is not None:
            raw_dest = surface.content_destination
            destination = (
                raw_dest
                if isinstance(raw_dest, ContentSink)
                else ContentSink(str(raw_dest).lower())
                if str(raw_dest).lower() in {item.value for item in ContentSink}
                else ContentSink.UNKNOWN
            )
        elif intent.op == StepOp.FILL:
            destination = ContentSink.FIELD
        elif intent.op in (StepOp.INVOKE, StepOp.RUN_SKILL):
            destination = ContentSink.TOOL
        else:
            destination = ContentSink.FIELD
        for source in content_sources:
            allowed_flow = (source, destination)
            if (
                allowed_flow not in profile.allowed_content_flows
                or allowed_flow in IMMUTABLE_CONTENT_FORBIDDEN
            ):
                extra = ("prohibition:content_flow_not_allowed",)
                return deny(
                    "prohibition:content_flow_not_allowed",
                    extra_reasons=extra,
                    scope_id=scope.id,
                    account=account,
                )

    for rule in surface.requested_rules:
        if not profile.reviewed_rules.get(rule, False):
            return deny("unreviewed_rule", scope_id=scope.id, account=account)

    effect = Effect.READ
    rate_limit = intent.effect
    effect = _max_effect(effect, rate_limit)
    autosave_requested = bool(
        surface.tags & {"autosave", "blur_autosave", "form_submit", "submit_on_blur", "auto_save"}
    ) or bool(
        target_spec is not None
        and (
            target_spec.autosave
            or target_spec.form_submit
            or bool(target_spec.tags & {"autosave", "blur_autosave", "form_submit"})
        )
    )
    autosave_effect = (
        target_spec.autosave_effect
        if target_spec is not None and target_spec.autosave_effect is not None
        else surface.autosave_effect
    )

    if intent.op == StepOp.INSPECT:
        op_effect = Effect.READ
    elif intent.op == StepOp.FILL:
        op_effect = Effect.DRAFT
        if autosave_requested:
            op_effect = _max_effect(op_effect, autosave_effect)
    elif intent.op == StepOp.CLICK:
        if target_spec is not None and target_spec.click_effect is not None:
            op_effect = target_spec.click_effect
        elif op_spec is not None and op_spec.known_effect:
            op_effect = op_spec.effect
        elif target_spec is not None and target_spec.effect is not None:
            op_effect = target_spec.effect
        else:
            op_effect = Effect.COMMIT
        click_words = set()
        if target_spec is not None:
            click_words |= _norm_words(target_spec.label)
            click_words |= _norm_words(target_spec.role)
            click_words |= set(target_spec.tags)
        click_words |= set(surface.tags)
        if op_spec is not None:
            click_words |= _norm_words(op_spec.id)
        if click_words & _COMMIT_WORDS or (
            target_spec is not None and target_spec.label.strip().lower() in _COMMIT_WORDS
        ):
            op_effect = _max_effect(op_effect, Effect.COMMIT)
        if autosave_requested:
            op_effect = _max_effect(op_effect, autosave_effect)
    elif intent.op == StepOp.PRESS:
        key = bindings.get("key")
        if op_spec is not None and op_spec.known_effect:
            op_effect = op_spec.effect
        else:
            op_effect = Effect.COMMIT
        if key == "Enter" or (target_spec is not None and target_spec.form_submit):
            op_effect = _max_effect(op_effect, Effect.COMMIT)
        if autosave_requested:
            op_effect = _max_effect(op_effect, autosave_effect)
    elif intent.op in (StepOp.SCROLL, StepOp.POINT):
        if op_spec is not None and op_spec.known_effect:
            op_effect = op_spec.effect
        else:
            op_effect = Effect.COMMIT
    else:
        op_effect = op_spec.effect if op_spec is not None and op_spec.known_effect else Effect.DENY
        if op_effect == Effect.DENY:
            return deny(
                "prohibition:unregistered_effect",
                scope_id=scope.id,
                account=account,
            )

    if (
        op_spec is not None
        and op_spec.known_effect
        and intent.op in _UI_TARGET_OPS
        and op_spec.effect == Effect.DENY
    ):
        return deny("denied_effect", scope_id=scope.id, account=account)
    effect = _max_effect(effect, op_effect, member_effect)
    if effect == Effect.DENY:
        return deny("denied_effect", scope_id=scope.id, account=account)

    registered_operation = bool(op_spec is not None and op_spec.known_effect)
    reversible = bool(op_spec is not None and op_spec.reversible)
    requires_approval = False
    required_fields: tuple[str, ...] = ()
    display_target = (
        target_spec.display_target
        if target_spec is not None and target_spec.display_target
        else str(intent.target)
    )
    display: dict[str, str | None] = {
        "account": scope.account,
        "recipient": None,
        "target": display_target,
        "diff": None,
        "amount": None,
    }

    if effect == Effect.DRAFT:
        if not profile.allow_reversible_drafts:
            return deny("drafts_disabled", scope_id=scope.id, account=account, effect=effect)
        if (
            op_spec is None
            or not op_spec.known_effect
            or op_spec.effect != Effect.DRAFT
            or not op_spec.reversible
        ):
            return deny(
                "prohibition:unregistered_effect",
                scope_id=scope.id,
                account=account,
                effect=effect,
                registered=registered_operation,
                reversible=reversible,
            )
        if members and not members_reversible:
            return deny(
                "draft_not_reversible",
                scope_id=scope.id,
                account=account,
                effect=effect,
                registered=registered_operation,
                reversible=reversible,
            )
    elif effect == Effect.COMMIT:
        requires_approval = True
        if not profile.allow_registered_operations:
            return deny("registered_operations_disabled", scope_id=scope.id, account=account)
        if op_spec is None or not op_spec.known_effect or op_spec.effect == Effect.DENY:
            return deny(
                "prohibition:unregistered_effect",
                scope_id=scope.id,
                account=account,
                effect=effect,
            )
        if op_spec.effect != Effect.COMMIT:
            return deny(
                "registered_effect_mismatch",
                scope_id=scope.id,
                account=account,
                effect=effect,
                registered=registered_operation,
                reversible=reversible,
            )
        if target_spec is not None and target_spec.label:
            label_lower = target_spec.label.strip().lower()
            if label_lower in _COMMIT_WORDS:
                pass
        op_tokens = (
            _norm_words(op_spec.id)
            | _norm_words(surface.surface)
            | set(op_spec.tags)
            | set(surface.tags)
            | _member_names(members)
            | _joined_tokens(
                [
                    target_spec.label if target_spec else None,
                    target_spec.role if target_spec else None,
                    target_spec.field_kind if target_spec else None,
                ]
            )
        )
        recipient_relevant, recipient_value = _collect_display_value(
            (
                "recipient",
                "to",
                "cc",
                "bcc",
                "email",
                "mail",
                "address",
                "phone",
            ),
            bindings=bindings,
            target=target_spec,
            surface=surface,
            op_spec=op_spec,
            members=members,
            attr="recipient",
        )
        if "recipient" in bindings:
            recipient_relevant = True
            rendered = _binding_display_value(bindings["recipient"])
            if rendered is not None:
                recipient_value = rendered
        if recipient_candidates:
            recipient_relevant = True
            recipient_value = ", ".join(sorted(set(recipient_candidates)))
        recipient_relevant = recipient_relevant or bool(
            op_tokens
            & {
                "send",
                "publish",
                "share",
                "email",
                "mail",
                "invite",
                "transfer",
                "upload",
                "post",
                "recipient",
                "message",
            }
        )
        if recipient_relevant:
            if not recipient_value:
                return deny(
                    "prohibition:approval_display_incomplete",
                    scope_id=scope.id,
                    account=account,
                    effect=effect,
                    registered=registered_operation,
                    reversible=reversible,
                )
            display["recipient"] = recipient_value
            required_fields = (*required_fields, "recipient")

        diff_relevant, diff_value = _collect_display_value(
            ("diff", "patch", "changes"),
            bindings=bindings,
            target=target_spec,
            surface=surface,
            op_spec=op_spec,
            members=members,
            attr="diff",
        )
        diff_relevant = diff_relevant or bool(
            op_tokens
            & {
                "edit",
                "delete",
                "remove",
                "destructive",
                "destructive_edit",
                "overwrite",
                "modify",
                "update",
                "patch",
                "write",
                "replace",
                "rename",
                "move",
            }
        )
        if diff_relevant:
            if not diff_value:
                return deny(
                    "prohibition:approval_display_incomplete",
                    scope_id=scope.id,
                    account=account,
                    effect=effect,
                    registered=registered_operation,
                    reversible=reversible,
                )
            display["diff"] = diff_value
            required_fields = (*required_fields, "diff")

        amount_relevant, amount_value = _collect_display_value(
            ("amount", "price", "total", "cost", "currency"),
            bindings=bindings,
            target=target_spec,
            surface=surface,
            op_spec=op_spec,
            members=members,
            attr="amount",
        )
        amount_relevant = amount_relevant or bool(
            op_tokens
            & {
                "purchase",
                "buy",
                "pay",
                "payment",
                "transfer",
                "checkout",
                "order",
                "price",
                "amount",
                "invoice",
                "billing",
                "refund",
            }
        )
        if amount_relevant:
            if not amount_value:
                return deny(
                    "prohibition:approval_display_incomplete",
                    scope_id=scope.id,
                    account=account,
                    effect=effect,
                    registered=registered_operation,
                    reversible=reversible,
                )
            display["amount"] = amount_value
            required_fields = (*required_fields, "amount")

        required_fields = ("account", "target", *required_fields)
        required_fields = tuple(dict.fromkeys(required_fields))
        for field_name in required_fields:
            if not display.get(field_name):
                return deny(
                    "prohibition:approval_display_incomplete",
                    scope_id=scope.id,
                    account=account,
                    effect=effect,
                    registered=registered_operation,
                    reversible=reversible,
                )

    reason = {
        Effect.READ: "read_in_scope",
        Effect.DRAFT: "registered_reversible_draft",
        Effect.COMMIT: "registered_commit_requires_approval",
    }[effect]
    resolved = {key: bindings[key] for key in sorted(bindings)}
    draft = Decision(
        allowed=True,
        effect=effect,
        reason=reason,
        reasons=(reason,),
        action_id=str(intent.action_id),
        task_id=str(task.id),
        policy_revision=profile.policy_revision,
        profile_digest=profile.digest,
        scope_id=scope.id,
        account=account,
        resource_version=resource_version,
        epoch=int(intent.epoch),
        requires_approval=requires_approval,
        required_display_fields=required_fields,
        display=display,
        resolved_values=resolved,
        registered_operation=registered_operation,
        reversible=reversible,
        intent_digest=digest_value,
        operation_digest="",
    )
    operation_digest = canonical_digest(operation_payload(draft, intent))
    decision = replace(draft, operation_digest=operation_digest)
    DECISIONS.put(
        DecisionRecord(
            decision=decision,
            controller=controller,
            authority=authority,
            profile_path=profile_path_text,
            profile_digest=profile.digest,
            created_ns=controller.now_ns(),
        )
    )
    return decision
