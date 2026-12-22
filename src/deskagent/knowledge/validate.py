"""Validation and narrowing-rule evaluation for the local knowledge store.

Every bundle is validated before storage and again on every load.  Validation
is deliberately local and conservative: it rejects coordinates/session refs in
maps, unknown fields/operators/expressions/loops/selectors in skills, and
unknown rule provenance or conditions on restrictive rules.  Rules can only
deny, require local confirmation or add a registered check; they never grant
authority.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from pydantic import ValidationError

from ..contracts.errors import ContractError, ErrorCode
from ..contracts.ports import Registry
from ..contracts.types import (
    CheckOp,
    is_opaque_id,
    parse_rfc3339_utc,
    strict_json_loads,
)
from .schema import (
    Anchor,
    MapDocument,
    NamedCheck,
    Rule,
    RuleSource,
    Skill,
    SkillStep,
    canonical_json_bytes,
)

__all__ = [
    "MAX_SKILL_OPERATIONS",
    "MAX_STEP_TIMEOUT_MS",
    "KnowledgeConflictError",
    "KnowledgeDisabledError",
    "KnowledgeError",
    "KnowledgeIntegrityError",
    "KnowledgeNotFoundError",
    "KnowledgePermissionError",
    "KnowledgeQuarantinedError",
    "KnowledgeRuleError",
    "KnowledgeScopeError",
    "KnowledgeValidationError",
    "RuleEvaluation",
    "ValidatedKnowledge",
    "evaluate_rules",
    "parse_map",
    "parse_rules",
    "parse_skill",
    "parse_strict_json",
    "rules_expired",
    "validate_bundle",
    "validate_map",
    "validate_rules",
    "validate_skill",
]

MAX_SKILL_OPERATIONS = 12
MAX_STEP_TIMEOUT_MS = 5000
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_UNSAFE_STRING_PATTERNS = (
    re.compile(r"^\s*[#.\[]"),
    re.compile(r"(?:^|[^A-Za-z0-9])(?:xpath|css|selector|javascript)\s*[:=]", re.I),
    re.compile(r"(?:^|[^A-Za-z0-9])(?:eval|exec|compile|system|popen)\s*\(", re.I),
    re.compile(r"://"),
    re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]"),
    re.compile(r"[;|`$]"),
    re.compile(r"\$\{|%[sd]\b"),
    re.compile(r"\b(?:loop|while|for\s+\w+\s+in|recursion|lambda|await)\b", re.I),
    re.compile(r"(?:^|[^A-Za-z0-9])(?:secret|password|passwd|api[_-]?key|token)\s*[:=]", re.I),
    re.compile(r"\b(?:sk|pk|ghp|xoxb)-[A-Za-z0-9_-]{8,}"),
)
_MAP_FORBIDDEN_KEYS = frozenset(
    {
        "x",
        "y",
        "coordinates",
        "coordinate",
        "coords",
        "bounds",
        "bbox",
        "bounding_box",
        "screen_x",
        "screen_y",
        "session",
        "session_id",
        "session_ref",
        "node_ref",
        "frame_id",
        "tab_id",
        "page_id",
        "run_id",
        "task_id",
        "selector",
        "css",
        "xpath",
        "script",
        "eval",
        "coordinate_ref",
        "pointer",
    }
)
_SKILL_FORBIDDEN_KEYS = frozenset(
    {
        "loop",
        "while",
        "for",
        "foreach",
        "recursion",
        "recursive",
        "expression",
        "expr",
        "eval",
        "script",
        "javascript",
        "selector",
        "css",
        "xpath",
        "x",
        "y",
        "coordinates",
        "coords",
        "bounds",
        "url",
        "uri",
        "endpoint",
        "network",
        "request",
        "http",
        "shell",
        "command",
        "cmd",
        "argv",
        "env",
        "secret",
        "password",
        "token",
        "secret_literal",
        "default",
        "children",
        "nested",
        "steps_nested",
        "code",
        "python",
        "subskill",
        "children_steps",
        "timeout_ms",
    }
)
_MAP_CHECK_KINDS = frozenset({"fact", "anchor", "reader"})


class KnowledgeError(ContractError):
    """Base error for knowledge validation, storage and execution failures."""

    code = ErrorCode.INVALID


class KnowledgeValidationError(KnowledgeError):
    """A knowledge document failed strict JSON, schema or semantic validation."""


class KnowledgeIntegrityError(KnowledgeError):
    """Stored bundle bytes/digests/manifest failed local integrity verification."""

    code = ErrorCode.MISMATCH


class KnowledgeScopeError(KnowledgeError):
    """A bundle, task, observation or rule belongs to another scope."""

    code = ErrorCode.MISMATCH


class KnowledgePermissionError(KnowledgeError):
    """A knowledge mutation or direct invocation lacked a local trusted capability."""

    code = ErrorCode.REFUSAL


class KnowledgeNotFoundError(KnowledgeError):
    """No bundle or active pointer matches the request."""

    code = ErrorCode.STALE


class KnowledgeDisabledError(KnowledgeError):
    """The bundle version is disabled or quarantined for this scope."""

    code = ErrorCode.BLOCKED


class KnowledgeQuarantinedError(KnowledgeDisabledError):
    """The bundle was quarantined after an unexpected verification result."""

    code = ErrorCode.UNCERTAIN


class KnowledgeRuleError(KnowledgeError):
    """A local rule blocked, expired or could not be evaluated safely."""

    code = ErrorCode.REFUSAL


class KnowledgeConflictError(KnowledgeError):
    """Compare-and-swap activation observed a concurrent pointer change."""

    code = ErrorCode.STALE


@dataclass(frozen=True)
class ValidatedKnowledge:
    map: MapDocument
    rules: tuple[Rule, ...]
    skill: Skill

    @property
    def app(self) -> str:
        return self.map.app

    @property
    def name(self) -> str:
        return self.skill.name

    @property
    def version(self) -> int:
        return self.skill.version


@dataclass(frozen=True)
class RuleEvaluation:
    """Result of evaluating all narrowing rules against trusted typed facts."""

    allowed: bool
    denied: bool
    requires_confirmation: bool
    additional_checks: tuple[str, ...]
    expired: bool
    unknown: bool
    reasons: tuple[str, ...]
    rule_ids: tuple[str, ...]

    @property
    def blocked(self) -> bool:
        return not self.allowed


def _safe_validation_error(exc: ValidationError, *, label: str) -> KnowledgeValidationError:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ())) or "$"
        message = str(error.get("msg", "invalid value"))
        parts.append(f"{location}: {message}")
    return KnowledgeValidationError(f"{label} invalid: {'; '.join(parts)}")


def parse_strict_json(payload: str | bytes | bytearray, *, label: str = "document") -> Any:
    """Parse strict JSON with duplicate/NUL/size/depth checks and no raw echoes."""
    try:
        return strict_json_loads(payload)
    except ContractError as exc:
        raise KnowledgeValidationError(f"{label} rejected: {exc}") from exc


def _parse_model(model: type[Any], payload: str | bytes | bytearray, *, label: str) -> Any:
    data = parse_strict_json(payload, label=label)
    if not isinstance(data, dict):
        raise KnowledgeValidationError(f"{label} must be a JSON object")
    if "v" in data and (type(data["v"]) is not int or data["v"] != 1):
        raise KnowledgeValidationError(f"{label} requires version integer 1")
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise _safe_validation_error(exc, label=label) from exc


def parse_map(payload: str | bytes | bytearray) -> MapDocument:
    return cast(MapDocument, _parse_model(MapDocument, payload, label="map"))


def parse_skill(payload: str | bytes | bytearray) -> Skill:
    return cast(Skill, _parse_model(Skill, payload, label="skill"))


def _parse_rule_file_payload(payload: Any) -> tuple[Rule, ...]:
    raw_rules: Any
    if isinstance(payload, list):
        raw_rules = payload
    elif isinstance(payload, dict) and set(payload) >= {"v", "rules"}:
        if type(payload.get("v")) is not int or payload.get("v") != 1:
            raise KnowledgeValidationError("rules file requires version integer 1")
        raw_rules = payload.get("rules")
    else:
        raise KnowledgeValidationError("rules.json must be a version-1 rule file or rule list")
    if not isinstance(raw_rules, list):
        raise KnowledgeValidationError("rules must be a list")
    rules: list[Rule] = []
    for index, raw_rule in enumerate(raw_rules):
        if not isinstance(raw_rule, dict):
            raise KnowledgeValidationError(f"rule[{index}] must be an object")
        try:
            rules.append(Rule.model_validate(raw_rule))
        except ValidationError as exc:
            raise _safe_validation_error(exc, label=f"rule[{index}]") from exc
    ids = [rule.id for rule in rules]
    if len(set(ids)) != len(ids):
        raise KnowledgeValidationError("rule ids must be unique in one bundle")
    return tuple(rules)


def parse_rules(payload: str | bytes | bytearray) -> tuple[Rule, ...]:
    data = parse_strict_json(payload, label="rules")
    return _parse_rule_file_payload(data)


def parse_datetime_utc(value: datetime | str | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
            raise KnowledgeValidationError("trusted time must be timezone-aware UTC")
        return value.astimezone(UTC)
    if isinstance(value, str):
        try:
            return parse_rfc3339_utc(value)
        except ValueError as exc:
            raise KnowledgeValidationError("trusted time must be RFC3339 UTC") from exc
    raise KnowledgeValidationError("trusted time has an unsupported type")


def _scan_forbidden(value: Any, *, forbidden_keys: frozenset[str], path: str = "$") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise KnowledgeValidationError(f"{path}: object keys must be strings")
            lowered = key.strip().lower()
            if lowered in forbidden_keys:
                raise KnowledgeValidationError(f"{path}: forbidden field {lowered!r}")
            _scan_forbidden(item, forbidden_keys=forbidden_keys, path=f"{path}.{lowered}")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _scan_forbidden(item, forbidden_keys=forbidden_keys, path=f"{path}[{index}]")
        return
    if isinstance(value, str):
        if "\x00" in value:
            raise KnowledgeValidationError(f"{path}: NUL is forbidden")
        return


def _looks_like_selector_or_expression(value: str) -> bool:
    if not isinstance(value, str) or not value:
        return True
    if len(value.encode("utf-8")) > 512:
        return True
    return any(pattern.search(value) for pattern in _UNSAFE_STRING_PATTERNS)


def _validate_anchor(anchor: Anchor, *, screen_id: str) -> None:
    if anchor.operation is not None:
        if not is_opaque_id(anchor.operation) or "." not in anchor.operation:
            raise KnowledgeValidationError("operation anchor must name a registered operation")
        if anchor.params is None or not anchor.params:
            raise KnowledgeValidationError("operation anchor requires non-empty params")
        if any(not is_opaque_id(param) for param in anchor.params):
            raise KnowledgeValidationError("operation anchor params must be opaque identifiers")
    else:
        if anchor.role is None or not anchor.role.strip():
            raise KnowledgeValidationError("UI anchor requires a stable role")
        if anchor.name is None or not anchor.name.strip():
            raise KnowledgeValidationError("UI anchor requires a stable name")
        if any(char in anchor.name for char in ("{", "}", "\n", "\r", "\t")):
            raise KnowledgeValidationError("UI anchor name must be stable literal text")
        if anchor.ancestor is not None and (
            not anchor.ancestor.strip()
            or any(char in anchor.ancestor for char in ("{", "}", "\n", "\r", "\t"))
        ):
            raise KnowledgeValidationError("UI anchor ancestor must be stable literal text")
    del screen_id


def _validate_named_check(name: str, check: NamedCheck, *, map_doc: MapDocument) -> None:
    if not is_opaque_id(name):
        raise KnowledgeValidationError("named check id must be an opaque identifier")
    if check.kind not in _MAP_CHECK_KINDS:  # pragma: no cover - Literal closed
        raise KnowledgeValidationError("named check uses an unsupported kind")
    if check.kind == "fact":
        if check.fact is None or check.op is None:
            raise KnowledgeValidationError("fact check requires fact and op")
        if not is_opaque_id(check.fact):
            raise KnowledgeValidationError("fact check fact name must be opaque")
        if check.op in (CheckOp.EQ, CheckOp.CONTAINS) and isinstance(
            check.value, (dict, list, tuple)
        ):
            raise KnowledgeValidationError("fact check values must be typed scalars")
    elif check.kind == "anchor":
        if check.anchor is None or check.state is None:
            raise KnowledgeValidationError("anchor check requires anchor and state")
        anchors = {anchor.id for screen in map_doc.screens for anchor in screen.anchors}
        if check.anchor not in anchors:
            raise KnowledgeValidationError("anchor check references an unknown anchor")
    else:
        if check.reader is None or check.subject is None or check.field is None:
            raise KnowledgeValidationError("reader check requires reader, subject and field")
        if check.op is None:
            raise KnowledgeValidationError("reader check requires an operation")
        if check.op in (CheckOp.EQ, CheckOp.CONTAINS) and check.slot is None:
            raise KnowledgeValidationError("reader equality check requires a slot")


def _validate_reader_registration(map_doc: MapDocument, registry: Registry | None) -> None:
    if registry is None:
        return
    for name, check in map_doc.checks.items():
        if check.kind != "reader":
            continue
        assert check.reader is not None and check.field is not None
        spec = registry.get_reader(check.reader)
        if spec is None:
            raise KnowledgeValidationError(
                f"named check {name!r} references an unregistered reader"
            )
        if check.field not in spec.fields and not registry.has_field(check.field):
            raise KnowledgeValidationError(
                f"named check {name!r} references an unregistered reader field"
            )


def validate_map(
    map_doc: MapDocument,
    *,
    registry: Registry | None = None,
    app: str | None = None,
) -> MapDocument:
    if not isinstance(map_doc, MapDocument):
        raise KnowledgeValidationError("map must be a parsed MapDocument")
    if app is not None and map_doc.app != app:
        raise KnowledgeValidationError("map app does not match the bundle app")
    _scan_forbidden(
        map_doc.model_dump(mode="json"),
        forbidden_keys=_MAP_FORBIDDEN_KEYS,
    )
    fp = map_doc.fingerprint
    if fp.account_scope != "$scope" and not fp.account_scope.strip():
        raise KnowledgeValidationError("fingerprint account_scope must be non-empty")
    if not fp.locale.strip() or len(fp.locale) > 64:
        raise KnowledgeValidationError("fingerprint locale must be a short non-empty string")
    if fp.app_build is not None and not fp.app_build.strip():
        raise KnowledgeValidationError("fingerprint app_build must be non-empty when present")
    for screen in map_doc.screens:
        for anchor in screen.anchors:
            _validate_anchor(anchor, screen_id=screen.id)
        for destination in screen.destinations.values():
            if destination.check is not None and destination.check not in map_doc.checks:
                raise KnowledgeValidationError("destination references an unknown named check")
    for name, check in map_doc.checks.items():
        _validate_named_check(name, check, map_doc=map_doc)
    _validate_reader_registration(map_doc, registry)
    return map_doc


def _known_check_registry(
    known_checks: Mapping[str, Sequence[str]] | Sequence[str] | Registry | None,
) -> Callable[[str], bool] | None:
    if known_checks is None:
        return None
    if hasattr(known_checks, "get_reader"):
        registry = cast(Registry, known_checks)

        def check_reader(value: str) -> bool:
            if "." not in value:
                return False
            reader_id, field = value.split(".", 1)
            spec = registry.get_reader(reader_id)
            if spec is None:
                return False
            return field in spec.fields or registry.has_field(field)

        return check_reader
    if isinstance(known_checks, Mapping):
        mapping: Mapping[str, Sequence[str]] = known_checks

        def check_mapping(value: str) -> bool:
            if value in mapping:
                return True
            if "." in value:
                reader_id, field = value.split(".", 1)
                fields = mapping.get(reader_id)
                return fields is not None and field in fields
            return False

        return check_mapping
    sequence: Sequence[str] = known_checks
    allowed = {str(item) for item in sequence}
    return lambda value: value in allowed


def validate_rules(
    rules: Sequence[Rule],
    *,
    scope_hash: str | None = None,
    now_utc: datetime | str | None = None,
    known_checks: Mapping[str, Sequence[str]] | Sequence[str] | Registry | None = None,
    reject_expired: bool = False,
    map_doc: MapDocument | None = None,
) -> tuple[Rule, ...]:
    if any(not isinstance(rule, Rule) for rule in rules):
        raise KnowledgeValidationError("rules must be parsed Rule objects")
    ids = [rule.id for rule in rules]
    if len(set(ids)) != len(ids):
        raise KnowledgeValidationError("rule ids must be unique")
    check_fn = _known_check_registry(known_checks)
    state: set[str] = set()
    if map_doc is not None:
        state.update(map_doc.checks)
    if isinstance(known_checks, (list, tuple, set, frozenset)):
        state.update(str(item) for item in known_checks)
    now = parse_datetime_utc(now_utc) if now_utc is not None else None
    for rule in rules:
        if not isinstance(rule.source, RuleSource):
            raise KnowledgeValidationError("rule source is not an allowed reviewed source")
        if rule.source == RuleSource.LOCAL_OPERATOR:
            if rule.revision < 1:
                raise KnowledgeValidationError("local operator rule requires revision >= 1")
        elif rule.source == RuleSource.BUNDLED_PROFILE and rule.revision < 1:
            raise KnowledgeValidationError("bundled rule requires revision >= 1")
        if scope_hash is not None and rule.scope != "$scope" and rule.scope != scope_hash:
            raise KnowledgeScopeError("rule scope does not match the bundle scope")
        if (
            rule.require not in ("deny", "confirm")
            and check_fn is not None
            and not check_fn(rule.require)
            and rule.require not in state
        ):
            raise KnowledgeValidationError(
                f"rule {rule.id!r} requires an unregistered additional check"
            )
        for fact_name, expected in rule.when.items():
            if not is_opaque_id(fact_name):
                raise KnowledgeValidationError("rule condition name must be opaque")
            if expected is not None and not isinstance(expected, (str, int, float, bool)):
                raise KnowledgeValidationError("rule equality values must be typed scalars")
        if rule.expires_utc is not None:
            expiry = parse_rfc3339_utc(rule.expires_utc)
            if reject_expired and now is not None and now >= expiry:
                raise KnowledgeRuleError(f"rule {rule.id!r} is expired")
    return tuple(rules)


def rules_expired(rules: Sequence[Rule], now_utc: datetime | str | None) -> tuple[str, ...]:
    now = parse_datetime_utc(now_utc)
    expired: list[str] = []
    for rule in rules:
        if rule.expires_utc is not None and now >= parse_rfc3339_utc(rule.expires_utc):
            expired.append(rule.id)
    return tuple(expired)


def _validate_skill_bindings(skill: Skill, map_doc: MapDocument) -> None:
    if len(skill.steps) > MAX_SKILL_OPERATIONS:
        raise KnowledgeValidationError(
            f"skill may contain at most {MAX_SKILL_OPERATIONS} operations"
        )
    anchors: dict[str, tuple[Anchor, str]] = {}
    for screen in map_doc.screens:
        for anchor in screen.anchors:
            anchors[anchor.id] = (anchor, screen.id)
    screens = {screen.id for screen in map_doc.screens}
    if skill.entry not in screens:
        raise KnowledgeValidationError("skill entry must reference a map screen")
    entry_screen = next(screen for screen in map_doc.screens if screen.id == skill.entry)
    if not entry_screen.entry:
        raise KnowledgeValidationError("skill entry must be the map entry screen")
    if not skill.name.startswith(f"{map_doc.app}."):
        raise KnowledgeValidationError("skill name must be app-qualified by map.app")
    if not skill.inputs:
        raise KnowledgeValidationError("skill must declare at least one typed input slot")
    for name, kind in skill.inputs.items():
        if not is_opaque_id(name):
            raise KnowledgeValidationError("skill input name must be opaque")
        if kind not in ("text", "int", "bool", "resource"):  # pragma: no cover
            raise KnowledgeValidationError("skill inputs cannot accept secret references")
    for index, step in enumerate(skill.steps):
        if not isinstance(step, SkillStep):  # pragma: no cover - schema closed
            raise KnowledgeValidationError("skill step must be a parsed SkillStep")
        if step.op not in ("click", "fill", "press", "scroll", "invoke", "inspect"):
            raise KnowledgeValidationError(f"step[{index}] uses an unsupported operator")
        if step.anchor not in anchors:
            raise KnowledgeValidationError(f"step[{index}] references an unknown anchor")
        anchor, _screen_id = anchors[step.anchor]
        if step.op == "invoke":
            if anchor.operation is None or anchor.params is None:
                raise KnowledgeValidationError(
                    f"step[{index}] invoke must bind an approved operation anchor"
                )
            expected_bind = set(anchor.params)
        else:
            if anchor.operation is not None:
                raise KnowledgeValidationError(
                    f"step[{index}] UI operator cannot target an operation anchor"
                )
            expected_bind = {
                "click": set(),
                "inspect": set(),
                "fill": {"value"},
                "press": {"key"},
                "scroll": {"delta"},
            }[step.op]
        if set(step.bind) != expected_bind:
            raise KnowledgeValidationError(
                f"step[{index}] bindings must match the approved operation parameters"
            )
        for arg_name, slot_name in step.bind.items():
            if not is_opaque_id(arg_name) or not is_opaque_id(slot_name):
                raise KnowledgeValidationError(f"step[{index}] bindings must be opaque names")
            if slot_name not in skill.inputs:
                raise KnowledgeValidationError(f"step[{index}] binds an undeclared input slot")
            if _looks_like_selector_or_expression(slot_name):
                raise KnowledgeValidationError(f"step[{index}] contains a raw literal")
            input_kind = skill.inputs[slot_name]
            if step.op in ("fill", "press") and input_kind != "text":
                raise KnowledgeValidationError(f"step[{index}] requires a text input slot")
            if step.op == "scroll" and input_kind != "int":
                raise KnowledgeValidationError(f"step[{index}] requires an int input slot")
        if step.check not in map_doc.checks:
            raise KnowledgeValidationError(f"step[{index}] references an unknown check")
        check = map_doc.checks[step.check]
        if check.kind == "reader" and check.slot is not None and check.slot not in skill.inputs:
            raise KnowledgeValidationError(
                f"step[{index}] check references an undeclared input slot"
            )
    for name in skill.post:
        if name not in map_doc.checks:
            raise KnowledgeValidationError("skill post references an unknown check")
        check = map_doc.checks[name]
        if check.kind == "reader" and check.slot is not None and check.slot not in skill.inputs:
            raise KnowledgeValidationError("skill post check references an undeclared input slot")
    for name in skill.inputs:
        if _looks_like_selector_or_expression(name):
            raise KnowledgeValidationError("skill input name contains an unsafe pattern")


def validate_skill(skill: Skill, map_doc: MapDocument) -> Skill:
    if not isinstance(skill, Skill):
        raise KnowledgeValidationError("skill must be a parsed Skill")
    if not isinstance(map_doc, MapDocument):
        raise KnowledgeValidationError("skill validation requires a parsed map")
    _scan_forbidden(
        skill.model_dump(mode="json"),
        forbidden_keys=_SKILL_FORBIDDEN_KEYS,
    )
    dumped = skill.model_dump(mode="json")
    # Scan all string values that are not trusted declaration names for raw
    # selectors/expressions/shell-like text or literals.
    raw_strings: list[tuple[str, Any]] = []

    def walk(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                walk(item, f"{path}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                walk(item, f"{path}[{index}]")
        elif isinstance(value, str):
            raw_strings.append((path, value))

    walk(dumped, "$")
    allowed_string_keys = {
        "$.v",
        "$.name",
        "$.version",
        "$.entry",
        "$.on_failure",
    }
    for path, value in raw_strings:
        if path in allowed_string_keys:
            if _looks_like_selector_or_expression(value):
                raise KnowledgeValidationError(f"{path}: unsafe literal text")
            continue
        if path.startswith("$.inputs.") and path.count(".") == 2:
            # input names and types are validated structurally
            continue
        if value in ("text", "int", "bool", "resource"):
            continue
        if _looks_like_selector_or_expression(value):
            raise KnowledgeValidationError(f"{path}: raw selector/expression/literal rejected")
    _validate_skill_bindings(skill, map_doc)
    return skill


def validate_bundle(
    map_doc: MapDocument,
    rules: Sequence[Rule],
    skill: Skill,
    *,
    app: str | None = None,
    name: str | None = None,
    version: int | None = None,
    scope_hash: str | None = None,
    now_utc: datetime | str | None = None,
    registry: Registry | None = None,
    known_checks: Mapping[str, Sequence[str]] | Sequence[str] | Registry | None = None,
    reject_expired: bool = False,
) -> ValidatedKnowledge:
    if not isinstance(map_doc, MapDocument):
        raise KnowledgeValidationError("bundle map must be a parsed MapDocument")
    if not isinstance(skill, Skill):
        raise KnowledgeValidationError("bundle skill must be a parsed Skill")
    if "." not in skill.name or skill.name.split(".", 1)[0] != map_doc.app:
        raise KnowledgeValidationError("skill name is not app-qualified")
    if app is not None and map_doc.app != app:
        raise KnowledgeValidationError("bundle app does not match the map")
    if name is not None and skill.name != name:
        raise KnowledgeValidationError("bundle name does not match the skill")
    if version is not None and skill.version != version:
        raise KnowledgeValidationError("bundle version does not match the skill")
    validate_map(map_doc, registry=registry, app=app)
    validated_rules = validate_rules(
        rules,
        scope_hash=scope_hash,
        now_utc=now_utc,
        known_checks=known_checks,
        reject_expired=reject_expired,
        map_doc=map_doc,
    )
    validate_skill(skill, map_doc)
    return ValidatedKnowledge(map=map_doc, rules=validated_rules, skill=skill)


def _type_exact_equal(actual: Any, expected: Any) -> bool:
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, (dict, list, tuple)):
        return False
    return bool(actual == expected)


def _fact_condition(rule: Rule, trusted_facts: Mapping[str, Any]) -> tuple[str, str | None]:
    """Return ('true'|'false'|'unknown', reason) for one rule's conditions."""
    for fact_name, expected in rule.when.items():
        if fact_name not in trusted_facts:
            return "unknown", f"unknown_fact:{fact_name}"
        actual = trusted_facts[fact_name]
        if isinstance(actual, (dict, list, tuple, set, bytes, bytearray)) or callable(actual):
            return "unknown", f"untrusted_fact:{fact_name}"
        if type(actual) is not type(expected):
            return "unknown", f"fact_type_mismatch:{fact_name}"
        if actual != expected:
            return "false", None
    return "true", None


def evaluate_rules(
    rules: Sequence[Rule],
    *,
    scope_hash: str,
    trusted_facts: Mapping[str, Any],
    now_utc: datetime | str | None,
    known_checks: Mapping[str, Sequence[str]] | Sequence[str] | Registry | None = None,
    map_checks: Mapping[str, NamedCheck] | None = None,
) -> RuleEvaluation:
    """Evaluate narrowing rules; unknown/expired/provenance failures fail closed."""
    now = parse_datetime_utc(now_utc)
    check_fn = _known_check_registry(known_checks)
    reasons: list[str] = []
    triggered_rules: list[str] = []
    additional: list[str] = []
    denied = False
    confirm = False
    unknown = False
    expired = False
    for rule in rules:
        if rule.source not in (RuleSource.LOCAL_OPERATOR, RuleSource.BUNDLED_PROFILE):
            unknown = True
            reasons.append("rule_source_not_reviewed")
            continue
        if rule.scope != "$scope" and rule.scope != scope_hash:
            # A rule scoped to another scope cannot be ignored if it was
            # loaded for this bundle; fail closed on scope mismatch.
            return RuleEvaluation(
                allowed=False,
                denied=True,
                requires_confirmation=False,
                additional_checks=(),
                expired=False,
                unknown=False,
                reasons=("rule_scope_mismatch",),
                rule_ids=(rule.id,),
            )
        if rule.expires_utc is not None and now >= parse_rfc3339_utc(rule.expires_utc):
            expired = True
            reasons.append("rule_expired")
            triggered_rules.append(rule.id)
            continue
        verdict, reason = _fact_condition(rule, trusted_facts)
        if verdict == "unknown":
            unknown = True
            reasons.append(reason or "rule_unknown_condition")
            triggered_rules.append(rule.id)
            continue
        if verdict == "false":
            continue
        triggered_rules.append(rule.id)
        requirement = rule.require
        if requirement == "deny":
            denied = True
            reasons.append(f"rule_denied:{rule.id}")
        elif requirement == "confirm":
            confirm = True
            reasons.append(f"rule_requires_confirmation:{rule.id}")
        else:
            registered = False
            if map_checks is not None and requirement in map_checks:
                registered = True
            if check_fn is not None:
                registered = registered or check_fn(requirement)
            if map_checks is None and check_fn is None:
                registered = True
            if not registered:
                unknown = True
                reasons.append("rule_check_not_registered")
            else:
                additional.append(requirement)
                reasons.append(f"rule_requires_check:{requirement}")
    allowed = not (denied or expired or unknown)
    return RuleEvaluation(
        allowed=allowed,
        denied=denied,
        requires_confirmation=confirm,
        additional_checks=tuple(dict.fromkeys(additional)),
        expired=expired,
        unknown=unknown,
        reasons=tuple(dict.fromkeys(reasons)),
        rule_ids=tuple(triggered_rules),
    )


def checked_scope_hash(scope_hash: str) -> str:
    if _SHA256_RE.fullmatch(scope_hash) is None:
        raise KnowledgeValidationError("scope hash must be a lowercase sha256 digest")
    return scope_hash


def digest_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def canonical_rule_file_bytes(rules: Sequence[Rule]) -> bytes:
    return canonical_json_bytes(
        {
            "v": 1,
            "rules": [rule.model_dump(mode="json") for rule in rules],
        }
    )


def file_digests_for(map_doc: MapDocument, rules: Sequence[Rule], skill: Skill) -> dict[str, str]:
    return {
        "map.json": digest_bytes(canonical_json_bytes(map_doc.model_dump(mode="json"))),
        "rules.json": digest_bytes(canonical_rule_file_bytes(rules)),
        "skill.json": digest_bytes(canonical_json_bytes(skill.model_dump(mode="json"))),
    }
