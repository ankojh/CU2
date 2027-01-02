"""Normalize approved semantic-anchor operations into ticket-10 skill DSL.

Only stable anchors from reviewed maps are accepted.  Values never appear in a
trace, so the only bindings produced are named trusted task slots with their
declared scalar types.  Free-text similarity is never used.  Divergent
branches, unregistered anchors/checks, commitments and missing slot/message
bindings are skipped rather than generalized.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from ..contracts.types import JsonScalar, SlotKind, SlotOrigin, Task
from ..improvement.cache import (
    DEFAULT_CACHE_MAX_ENTRIES,
    DEFAULT_CACHE_TTL_S,
    BoundedSemanticCache,
    CacheInvalidationReason,
    CacheKey,
)
from ..knowledge.registry import KnowledgeRegistry, LoadedBundle
from ..knowledge.schema import (
    Anchor,
    MapDocument,
    Rule,
    Skill,
    SkillStep,
    canonical_json_bytes,
)
from ..knowledge.validate import (
    KnowledgeError,
    KnowledgeValidationError,
    validate_bundle,
)
from ..resources import resource_path
from .capture import LearningValidationError, TraceRecord

__all__ = [
    "NormalizationSkip",
    "NormalizedProcedure",
    "ReviewedMap",
    "group_key_for",
    "invalidate_profile_cache",
    "load_maps_from_registry",
    "load_reviewed_profile",
    "normalize_trace",
    "profile_cache_stats",
    "profile_name_for_family",
    "reset_profile_cache_stats",
    "set_profile_cache_enabled",
]

_SLOT_TYPES = ("text", "int", "bool", "resource")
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
_SAFE_SUFFIX_RE = re.compile(r"[^A-Za-z0-9_]+")
_PROFILE_NAMES = ("orders", "tools", "desktop", "base")
_CACHE_CONFIG_PATH = Path(__file__).resolve().parent.parent / "improvement" / "cache_config.json"


def _load_profile_cache_config() -> tuple[bool, int, float]:
    """Load bounded profile cache defaults from improvement/cache_config.json."""
    try:
        raw = json.loads(_CACHE_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True, DEFAULT_CACHE_MAX_ENTRIES, DEFAULT_CACHE_TTL_S
    if not isinstance(raw, dict):
        return True, DEFAULT_CACHE_MAX_ENTRIES, DEFAULT_CACHE_TTL_S
    enabled = bool(raw.get("profile_cache_enabled", True))
    try:
        max_entries = max(1, int(raw.get("profile_cache_max_entries", DEFAULT_CACHE_MAX_ENTRIES)))
    except (TypeError, ValueError):
        max_entries = DEFAULT_CACHE_MAX_ENTRIES
    try:
        ttl_s = max(0.1, float(raw.get("profile_cache_ttl_s", DEFAULT_CACHE_TTL_S)))
    except (TypeError, ValueError):
        ttl_s = DEFAULT_CACHE_TTL_S
    return enabled, max_entries, ttl_s


_CFG_ENABLED, _CFG_MAX_ENTRIES, _CFG_TTL_S = _load_profile_cache_config()
_PROFILE_CACHE: BoundedSemanticCache[Mapping[str, Any]] = BoundedSemanticCache(
    name="learning_profiles",
    max_entries=_CFG_MAX_ENTRIES,
    ttl_s=_CFG_TTL_S,
    enabled=_CFG_ENABLED,
)
_PROFILE_NAME_CACHE: BoundedSemanticCache[str] = BoundedSemanticCache(
    name="learning_profile_names",
    max_entries=_CFG_MAX_ENTRIES,
    ttl_s=_CFG_TTL_S,
    enabled=_CFG_ENABLED,
)
_LAST_PROFILES_REVISION: str | None = None


def _profiles_revision() -> str:
    """Compute a lightweight revision token from profile file metadata."""
    parts: list[str] = []
    for name in _PROFILE_NAMES:
        try:
            st = resource_path(f"profiles/{name}.json").stat()
            parts.append(f"{name}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{name}:missing")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def _is_feature_disabled_on_disk(feature: str = "profile_cache") -> bool:
    import os

    env_disabled = os.environ.get("DESKAGENT_DISABLED_FEATURES", "")
    if feature in {item.strip() for item in env_disabled.split(",") if item.strip()}:
        return True
    state_root = os.environ.get("DESKAGENT_IMPROVEMENT_STATE_DIR")
    if state_root:
        df_path = Path(state_root) / "disabled_features.json"
    else:
        df_path = Path.home() / ".local" / "share" / "cu2-improvement" / "disabled_features.json"
    try:
        raw = json.loads(df_path.read_text(encoding="utf-8"))
        return isinstance(raw, list) and feature in raw
    except (OSError, ValueError):
        return False


def _sync_revision() -> str:
    global _LAST_PROFILES_REVISION
    if _is_feature_disabled_on_disk("profile_cache"):
        set_profile_cache_enabled(False)
    rev = _profiles_revision()
    if _LAST_PROFILES_REVISION is not None and rev != _LAST_PROFILES_REVISION:
        _PROFILE_CACHE.invalidate("drift")
        _PROFILE_NAME_CACHE.invalidate("drift")
    _LAST_PROFILES_REVISION = rev
    return rev


def profile_cache_stats() -> dict[str, int | float | bool]:
    """Return combined content-free stats for the bounded profile caches."""
    body = _PROFILE_CACHE.stats()
    names = _PROFILE_NAME_CACHE.stats()
    hits = body.hits + names.hits
    misses = body.misses + names.misses
    total = hits + misses
    return {
        "hits": hits,
        "misses": misses,
        "stores": body.stores + names.stores,
        "invalidations": body.invalidations + names.invalidations,
        "evictions": body.evictions + names.evictions,
        "bypassed": body.bypassed + names.bypassed,
        "rejected_non_cacheable": body.rejected_non_cacheable + names.rejected_non_cacheable,
        "work_avoided": body.work_avoided + names.work_avoided,
        "hit_rate": round(hits / total, 4) if total > 0 else 0.0,
        "size": body.size + names.size,
        "max_entries": body.max_entries,
        "ttl_s": body.ttl_s,
        "enabled": body.enabled and names.enabled,
        "epoch": body.epoch,
    }


def invalidate_profile_cache(
    reason: CacheInvalidationReason = "manual",
) -> int:
    """Invalidate cached profile lookups immediately."""
    return _PROFILE_CACHE.invalidate(reason) + _PROFILE_NAME_CACHE.invalidate(reason)


def set_profile_cache_enabled(enabled: bool) -> None:
    """Enable or disable bounded profile caching with clean fallback."""
    _PROFILE_CACHE.set_enabled(enabled)
    _PROFILE_NAME_CACHE.set_enabled(enabled)


def reset_profile_cache_stats() -> None:
    """Reset telemetry counters on both profile caches."""
    _PROFILE_CACHE.reset_stats()
    _PROFILE_NAME_CACHE.reset_stats()


class NormalizationSkip(Exception):
    """Typed reason one trace or branch was skipped during normalization."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ReviewedMap:
    """One reviewed map/rules source used for anchor normalization."""

    map_doc: MapDocument
    rules: tuple[Rule, ...]
    source_digest: str
    source_name: str
    source_version: int


@dataclass(frozen=True)
class NormalizedProcedure:
    scope_hash: str
    family: str
    profile_rev: str
    entry_signature: str
    map_doc: MapDocument
    rules: tuple[Rule, ...]
    skill: Skill
    inputs: Mapping[str, str]
    effects: tuple[str, ...]
    check_ids: tuple[str, ...]
    transition_keys: tuple[str, ...]
    map_source_digest: str
    map_source_name: str
    map_source_version: int
    trace_ids: tuple[str, ...]
    source_task_ids: tuple[str, ...]
    fingerprint_key: str
    group_key: tuple[Any, ...]
    provenance_manifest: Mapping[str, Any]


def load_reviewed_profile(family: str) -> Mapping[str, Any]:
    """Load the reviewed policy/profile capability metadata for one family."""
    rev = _sync_revision()
    key = profile_name_for_family(family)
    cache_key = CacheKey(
        scope="learning_profiles",
        revision=rev,
        namespace="profile_body",
        item_id=key,
    )

    def _load() -> Mapping[str, Any]:
        path = resource_path(f"profiles/{key}.json")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LearningValidationError(
                "reviewed profile capability metadata is unavailable"
            ) from exc
        if not isinstance(raw, dict):
            raise LearningValidationError("reviewed profile capability metadata is malformed")
        return cast(Mapping[str, Any], raw)

    value, _hit = _PROFILE_CACHE.get_or_load(
        cache_key,
        _load,
        effect_kind="read_only",
        work_cost=1,
    )
    return value


def _scan_profile_name(family: str) -> tuple[str, int]:
    files_read = 0
    for name in _PROFILE_NAMES:
        files_read += 1
        raw = json.loads(resource_path(f"profiles/{name}.json").read_text(encoding="utf-8"))
        aliases = raw.get("aliases", [])
        if raw.get("id") == family or (isinstance(aliases, list) and family in aliases):
            return name, files_read
        if family.startswith(str(raw.get("id", "")) + "."):
            return name, files_read
    return "base", files_read


def profile_name_for_family(family: str) -> str:
    rev = _sync_revision()
    cache_key = CacheKey(
        scope="learning_profiles",
        revision=rev,
        namespace="profile_name",
        item_id=family or "__empty__",
    )
    lookup = _PROFILE_NAME_CACHE.get(cache_key, effect_kind="read_only")
    if lookup.hit and lookup.value is not None:
        return lookup.value
    start_epoch = _PROFILE_NAME_CACHE.epoch
    name, files_read = _scan_profile_name(family)
    _PROFILE_NAME_CACHE.put(
        cache_key,
        name,
        effect_kind="read_only",
        work_cost=files_read,
        expected_epoch=start_epoch,
    )
    return name


def _map_source_digest(map_doc: MapDocument, rules: Sequence[Rule]) -> str:
    return hashlib.sha256(
        b"deskagent.learning.reviewed-map.v1\x00"
        + canonical_json_bytes(
            {
                "map": map_doc.model_dump(mode="json"),
                "rules": [rule.model_dump(mode="json") for rule in rules],
            }
        )
    ).hexdigest()


def _reviewed_map_from_bundle(bundle: LoadedBundle) -> ReviewedMap:
    return ReviewedMap(
        map_doc=bundle.map,
        rules=tuple(bundle.rules),
        source_digest=_map_source_digest(bundle.map, bundle.rules),
        source_name=bundle.name,
        source_version=bundle.version,
    )


def load_maps_from_registry(
    registry: KnowledgeRegistry,
    scope: Any,
    *,
    families: Sequence[str] = (),
    extra_maps: Sequence[ReviewedMap] = (),
) -> list[ReviewedMap]:
    """Load integrity-checked map/rules sources from active/history bundles."""
    if not isinstance(registry, KnowledgeRegistry):
        raise LearningValidationError("map loading requires a KnowledgeRegistry")
    seen: set[str] = set()
    result: list[ReviewedMap] = []

    def _add(bundle: LoadedBundle) -> None:
        if bundle.digest in seen:
            return
        seen.add(bundle.digest)
        result.append(_reviewed_map_from_bundle(bundle))

    for bundle in registry.active_bundles(scope):
        _add(bundle)
    apps: set[str] = set()
    for family in families:
        if family and "." in family:
            apps.add(family.split(".", 1)[0])
        elif family:
            apps.add(family)
    for app in sorted(apps):
        try:
            for bundle in registry.history(scope, app):
                _add(bundle)
        except KnowledgeError:
            continue
    for item in extra_maps:
        if isinstance(item, ReviewedMap) and item.source_digest not in seen:
            seen.add(item.source_digest)
            result.append(item)
    return result


def _anchor_lookup(map_doc: MapDocument) -> dict[str, tuple[Anchor, str]]:
    result: dict[str, tuple[Anchor, str]] = {}
    for screen in map_doc.screens:
        for anchor in screen.anchors:
            result.setdefault(anchor.id, (anchor, screen.id))
    return result


def _select_map(trace: TraceRecord, maps: Sequence[ReviewedMap]) -> ReviewedMap:
    app = trace.family.split(".", 1)[0]
    candidates = [item for item in maps if item.map_doc.app == app]
    if not candidates:
        candidates = list(maps)
    profile_matches = [
        item for item in candidates if item.map_doc.fingerprint.profile_version == trace.profile_rev
    ]
    if profile_matches:
        candidates = profile_matches
    if not candidates:
        raise NormalizationSkip("unregistered_anchor")
    for item in candidates:
        anchors = _anchor_lookup(item.map_doc)
        if all(anchor_id in anchors for anchor_id in trace.semantic_anchor_ids):
            return item
    return candidates[0]


def _profile_operation(profile: Mapping[str, Any], operation_id: str) -> Mapping[str, Any] | None:
    operations = profile.get("operations", [])
    if not isinstance(operations, list):
        return None
    for item in operations:
        if isinstance(item, dict) and item.get("id") == operation_id:
            return cast(Mapping[str, Any], item)
    return None


def _profile_target(profile: Mapping[str, Any], anchor: Anchor) -> Mapping[str, Any] | None:
    targets = profile.get("targets", [])
    if not isinstance(targets, list):
        return None
    for item in targets:
        if (
            isinstance(item, dict)
            and item.get("role") == anchor.role
            and item.get("name") == anchor.name
        ):
            return cast(Mapping[str, Any], item)
    return None


def _reviewed_effect(profile: Mapping[str, Any], anchor: Anchor, op: str) -> str:
    if anchor.operation is not None:
        raw = _profile_operation(profile, anchor.operation)
        if raw is None:
            raise NormalizationSkip("unknown_effect")
        if raw.get("known_effect") is not True:
            raise NormalizationSkip("unknown_effect")
        op_effect = raw.get("effect")
        if op_effect == "commit":
            raise NormalizationSkip("commitment")
        if op_effect not in ("read", "draft"):
            raise NormalizationSkip("unknown_effect")
        return str(op_effect)
    target = _profile_target(profile, anchor)
    if target is None:
        raise NormalizationSkip("unknown_effect")
    key = {
        "fill": "fill_effect",
        "click": "click_effect",
        "press": "press_effect",
    }.get(op)
    effect: Any = target.get(key) if key is not None else None
    if effect is None:
        operation_id = target.get("operation")
        if isinstance(operation_id, str):
            raw_op = _profile_operation(profile, operation_id)
            if raw_op is None or raw_op.get("known_effect") is not True:
                raise NormalizationSkip("unknown_effect")
            effect = raw_op.get("effect")
        elif op in ("inspect", "scroll"):
            effect = "read"
        else:
            raise NormalizationSkip("unknown_effect")
    if effect == "commit":
        raise NormalizationSkip("commitment")
    if effect not in ("read", "draft"):
        raise NormalizationSkip("unknown_effect")
    return str(effect)


def _skill_name(app: str, family: str) -> str:
    suffix = family.split(".", 1)[1] if "." in family else family
    cleaned = _SAFE_SUFFIX_RE.sub("_", suffix).strip("_") or "procedure"
    max_suffix = max(1, 63 - len(app) - len(".learned_"))
    cleaned = cleaned[:max_suffix]
    return f"{app}.learned_{cleaned}"


def _reader_check_id(reader: str, field: str) -> str:
    candidate = f"{reader}.{field}"
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", candidate):
        return candidate
    return "check." + hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:16]


def _step_check_name(
    map_doc: MapDocument,
    anchor: Anchor,
    screen_id: str,
    *,
    anchor_id: str,
) -> str:
    screen = next(item for item in map_doc.screens if item.id == screen_id)
    transitions = [item for item in screen.allowed_transitions if item.via == anchor_id]
    if len(transitions) > 1:
        raise NormalizationSkip("divergent_branch")
    if transitions:
        transition = transitions[0]
        predicate = (
            screen.destinations.get(transition.destination)
            if transition.destination is not None
            else None
        )
        if predicate is not None and predicate.check is not None:
            if predicate.check not in map_doc.checks:
                raise NormalizationSkip("unregistered_check")
            return predicate.check
    for name, check in map_doc.checks.items():
        if check.kind == "anchor" and check.anchor == anchor_id and check.state == "present":
            return name
    for name, check in map_doc.checks.items():
        if check.kind == "reader" and check.op is not None:
            return name
    raise NormalizationSkip("missing_check_registration")


def _transition_key_for(map_doc: MapDocument, anchor_id: str) -> tuple[str, ...]:
    keys: list[str] = []
    for screen in map_doc.screens:
        for transition in screen.allowed_transitions:
            if transition.via == anchor_id:
                keys.append(
                    f"{screen.id}->{transition.to}:{transition.via}:{transition.destination or ''}"
                )
    return tuple(dict.fromkeys(keys))


def _slot_type_map(trace: TraceRecord) -> dict[str, str]:
    result: dict[str, str] = {}
    for name, kind in zip(trace.slot_names, trace.slot_types, strict=True):
        if kind not in _SLOT_TYPES:
            raise NormalizationSkip("invalid_slot_type")
        existing = result.get(name)
        if existing is not None and existing != kind:
            raise NormalizationSkip("divergent_branch")
        result[name] = kind
    return result


def normalize_trace(
    trace: TraceRecord,
    maps: Sequence[ReviewedMap],
) -> NormalizedProcedure:
    """Normalize one strict trace into a straight-line reviewed-map skill."""
    if len(trace.ordered_op_ids) < 2 or len(trace.ordered_op_ids) > 12:
        raise NormalizationSkip("step_count_out_of_range")
    if len(trace.ordered_op_ids) != len(trace.semantic_anchor_ids):
        raise NormalizationSkip("divergent_branch")
    reviewed_map = _select_map(trace, maps)
    map_doc = reviewed_map.map_doc
    anchors = _anchor_lookup(map_doc)
    all_types = _slot_type_map(trace)
    profile = load_reviewed_profile(trace.family)
    used_slots: dict[str, str] = {}
    slot_cursor = 0
    steps: list[SkillStep] = []
    effects: list[str] = []
    map_transitions: list[str] = []
    for index, (op, anchor_id) in enumerate(
        zip(trace.ordered_op_ids, trace.semantic_anchor_ids, strict=True)
    ):
        found = anchors.get(anchor_id)
        if found is None:
            raise NormalizationSkip("unregistered_anchor")
        anchor, screen_id = found
        if anchor.operation is not None:
            if op != "invoke":
                raise NormalizationSkip("divergent_branch")
        elif op not in ("click", "fill", "press", "scroll", "inspect"):
            raise NormalizationSkip("divergent_branch")
        bind: dict[str, str] = {}
        if op == "invoke":
            params = list(anchor.params or [])
            if not params or slot_cursor + len(params) > len(trace.slot_names):
                raise NormalizationSkip("missing_slot_binding")
            for param in params:
                slot_name = trace.slot_names[slot_cursor]
                slot_type = trace.slot_types[slot_cursor]
                slot_cursor += 1
                _bind_slot(used_slots, bind, param, slot_name, slot_type, all_types)
                if param.lower() in _DESTINATION_ARG_NAMES and slot_type not in (
                    "text",
                    "resource",
                ):
                    raise NormalizationSkip("invalid_slot_type")
        elif op in ("fill", "press", "scroll"):
            if slot_cursor >= len(trace.slot_names):
                raise NormalizationSkip("missing_slot_binding")
            slot_name = trace.slot_names[slot_cursor]
            slot_type = trace.slot_types[slot_cursor]
            slot_cursor += 1
            arg_name = {"fill": "value", "press": "key", "scroll": "delta"}[op]
            _bind_slot(used_slots, bind, arg_name, slot_name, slot_type, all_types)
            if op in ("fill", "press") and slot_type != "text":
                raise NormalizationSkip("invalid_slot_type")
            if op == "scroll" and slot_type != "int":
                raise NormalizationSkip("invalid_slot_type")
        else:
            if slot_cursor < len(trace.slot_names):
                # Extra bindings on click/inspect are divergent/unrecognized.
                raise NormalizationSkip("divergent_branch")
        effect = _reviewed_effect(profile, anchor, op)
        step_check = _step_check_name(map_doc, anchor, screen_id, anchor_id=anchor_id)
        check_def = map_doc.checks[step_check]
        if (
            check_def.kind == "reader"
            and check_def.slot is not None
            and check_def.slot not in used_slots
        ):
            raise NormalizationSkip("missing_slot_binding")
        step_op = cast(Any, op)
        steps.append(SkillStep(op=step_op, anchor=anchor_id, bind=bind, check=step_check))
        effects.append(effect)
        map_transitions.extend(_transition_key_for(map_doc, anchor_id))
        del index
    if slot_cursor != len(trace.slot_names):
        raise NormalizationSkip("divergent_branch")
    map_transitions = list(dict.fromkeys(map_transitions))
    if trace.transition_keys:
        if set(trace.transition_keys) != set(map_transitions):
            raise NormalizationSkip("divergent_branch")
        transition_keys = list(trace.transition_keys)
    else:
        transition_keys = map_transitions
    post: list[str] = []
    for name, check in map_doc.checks.items():
        if check.kind != "reader" or check.reader is None or check.field is None:
            continue
        check_id = _reader_check_id(check.reader, check.field)
        if check_id not in trace.check_ids:
            continue
        if check.slot is not None and check.slot not in used_slots:
            raise NormalizationSkip("missing_slot_binding")
        if name not in post:
            post.append(name)
    if not post:
        raise NormalizationSkip("check_not_in_map")
    if not used_slots:
        raise NormalizationSkip("missing_slot_binding")
    skill_name = _skill_name(map_doc.app, trace.family)
    try:
        skill = Skill(
            v=1,
            name=skill_name,
            version=1,
            entry=next(screen.id for screen in map_doc.screens if screen.entry),
            inputs=cast(
                dict[str, Any],
                {name: kind for name, kind in used_slots.items()},
            ),
            steps=steps,
            post=post,
            on_failure="stop_refresh",
        )
        validate_bundle(
            map_doc,
            reviewed_map.rules,
            skill,
            app=map_doc.app,
            name=skill.name,
            version=skill.version,
            scope_hash=trace.scope_hash,
            reject_expired=False,
        )
    except NormalizationSkip:
        raise
    except (KnowledgeError, KnowledgeValidationError, ValueError) as exc:
        raise NormalizationSkip("schema_invalid") from exc
    fingerprint_key = canonical_json_bytes(map_doc.fingerprint.model_dump(mode="json")).decode(
        "utf-8"
    )
    provenance = {
        "v": 1,
        "format": "deskagent.learning.provenance.v1",
        "scope_hash": trace.scope_hash,
        "family": trace.family,
        "profile_rev": trace.profile_rev,
        "entry_signature": trace.entry_signature,
        "ordered_op_ids": list(trace.ordered_op_ids),
        "semantic_anchor_ids": list(trace.semantic_anchor_ids),
        "slot_names": list(trace.slot_names),
        "slot_types": list(trace.slot_types),
        "check_ids": list(trace.check_ids),
        "transition_keys": list(transition_keys),
        "map_source_digest": reviewed_map.source_digest,
        "map_source_name": reviewed_map.source_name,
        "map_source_version": reviewed_map.source_version,
        "trace_ids": [trace.trace_id],
    }
    group_key = (
        trace.scope_hash,
        trace.family,
        trace.profile_rev,
        trace.entry_signature,
        fingerprint_key,
        tuple(trace.ordered_op_ids),
        tuple(trace.semantic_anchor_ids),
        tuple(trace.slot_names),
        tuple(trace.slot_types),
        tuple(trace.check_ids),
        tuple(transition_keys),
    )
    return NormalizedProcedure(
        scope_hash=trace.scope_hash,
        family=trace.family,
        profile_rev=trace.profile_rev,
        entry_signature=trace.entry_signature,
        map_doc=map_doc,
        rules=reviewed_map.rules,
        skill=skill,
        inputs=modified_copy(inputs=used_slots),
        effects=tuple(effects),
        check_ids=tuple(trace.check_ids),
        transition_keys=tuple(transition_keys),
        map_source_digest=reviewed_map.source_digest,
        map_source_name=reviewed_map.source_name,
        map_source_version=reviewed_map.source_version,
        trace_ids=(trace.trace_id,),
        source_task_ids=(),
        fingerprint_key=fingerprint_key,
        group_key=group_key,
        provenance_manifest=provenance,
    )


def modified_copy(*, inputs: Mapping[str, str]) -> Mapping[str, str]:
    return dict(inputs)


def _bind_slot(
    used_slots: dict[str, str],
    bind: dict[str, str],
    arg_name: str,
    slot_name: str,
    slot_type: str,
    all_types: Mapping[str, str],
) -> None:
    if all_types.get(slot_name) != slot_type:
        raise NormalizationSkip("divergent_branch")
    existing = used_slots.get(slot_name)
    if existing is not None and existing != slot_type:
        raise NormalizationSkip("divergent_branch")
    used_slots[slot_name] = slot_type
    bind[arg_name] = slot_name


def group_key_for(trace: TraceRecord, maps: Sequence[ReviewedMap]) -> tuple[Any, ...]:
    """Group by scope, family, fingerprint and ordered operation/check sequence."""
    reviewed_map = _select_map(trace, maps)
    fingerprint_key = canonical_json_bytes(
        reviewed_map.map_doc.fingerprint.model_dump(mode="json")
    ).decode("utf-8")
    return (
        trace.scope_hash,
        trace.family,
        trace.profile_rev,
        trace.entry_signature,
        fingerprint_key,
        tuple(trace.ordered_op_ids),
        tuple(trace.semantic_anchor_ids),
        tuple(trace.slot_names),
        tuple(trace.slot_types),
        tuple(trace.check_ids),
        tuple(trace.transition_keys),
    )


def slot_kind_to_input(kind: SlotKind) -> str | None:
    mapping = {
        SlotKind.TEXT: "text",
        SlotKind.INT: "int",
        SlotKind.BOOL: "bool",
        SlotKind.RESOURCE: "resource",
    }
    return mapping.get(kind)


def slot_origin_is_safe_for_control(origin: SlotOrigin) -> bool:
    return origin == SlotOrigin.USER


def _placeholder_types(task: Task) -> dict[str, str]:
    result: dict[str, str] = {}
    for name, slot in task.slots.items():
        atom: JsonScalar = slot.value
        del atom
        mapping = slot_kind_to_input(slot.kind)
        if mapping is not None:
            result[name] = mapping
    return result
