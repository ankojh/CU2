"""Group verified demonstrations, lint and store DRAFT proposals outside the registry.

Mining requires at least three verified demonstrations on distinct source task
records.  Duplicate traces from the same task never inflate that count.  No
planner/model call, automatic rule invention or map edit occurs here; proposals
remain DRAFT JSON files in the private learning store until explicit replay and
typed operator approval publish them through ticket 10's registry.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast

from pydantic import Field, field_validator, model_validator

from ..contracts.types import Scope, WireModel
from ..knowledge.registry import (
    KnowledgeRegistry,
    active_pointer_digest,
    compute_bundle_digest,
    scope_hash,
)
from ..knowledge.schema import (
    MapDocument,
    Rule,
    Skill,
    canonical_json_bytes,
)
from ..knowledge.validate import (
    KnowledgeError,
    file_digests_for,
    parse_strict_json,
    validate_bundle,
)
from .capture import (
    LearningError,
    LearningIntegrityError,
    LearningStore,
    LearningValidationError,
)
from .normalize import (
    NormalizationSkip,
    NormalizedProcedure,
    ReviewedMap,
    load_maps_from_registry,
    load_reviewed_profile,
    normalize_trace,
)

__all__ = [
    "LintResult",
    "MiningReport",
    "ProposalDocument",
    "ProvenanceManifest",
    "compute_review_digest",
    "lint_proposal",
    "load_proposal",
    "mine_candidates",
    "proposal_cost_summary",
    "readable_proposal_review",
    "validate_proposal_document",
    "verify_proposal_sources",
]

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
_SLOT_TYPES = ("text", "int", "bool", "resource")
_EFFECTS = ("read", "draft")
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
_SUSPICIOUS_INPUT_RE = re.compile(r"(secret|password|passwd|token|api[_-]?key|credential)", re.I)


class ProvenanceManifest(WireModel):
    v: Literal[1]
    format: Literal["deskagent.learning.provenance.v1"]
    scope_hash: str
    family: str
    profile_rev: str
    entry_signature: str
    ordered_op_ids: list[str]
    semantic_anchor_ids: list[str]
    slot_names: list[str]
    slot_types: list[str]
    check_ids: list[str]
    transition_keys: list[str]
    map_source_digest: str
    map_source_name: str
    map_source_version: int = Field(ge=1)
    source_task_ids: list[str]
    trace_ids: list[str]

    @field_validator("scope_hash", "map_source_digest", "entry_signature")
    @classmethod
    def _check_hash(cls, value: str) -> str:
        if _HEX64_RE.fullmatch(value) is None:
            raise ValueError("provenance hashes must be lowercase sha256")
        return value

    @field_validator("slot_types")
    @classmethod
    def _check_slot_types(cls, value: list[str]) -> list[str]:
        if any(item not in _SLOT_TYPES for item in value):
            raise ValueError("provenance slot types must be supported typed slots")
        return value

    @field_validator("source_task_ids", "trace_ids")
    @classmethod
    def _check_ids(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("provenance source/trace ids must be unique")
        for item in value:
            if not isinstance(item, str) or _SAFE_TOKEN_RE.fullmatch(item) is None:
                raise ValueError("provenance ids must be safe tokens")
        return value


class ProposalDocument(WireModel):
    """Immutable DRAFT proposal content stored outside the active registry."""

    v: Literal[1]
    format: Literal["deskagent.learning.proposal.v1"]
    scope_hash: str
    family: str
    profile_rev: str
    entry_signature: str
    app: str
    name: str
    version: int = Field(ge=1)
    digest: str
    map: MapDocument
    rules: list[Rule]
    skill: Skill
    inputs: dict[str, Literal["text", "int", "bool", "resource"]]
    effects: list[str]
    check_ids: list[str]
    transition_keys: list[str]
    provenance: ProvenanceManifest
    base_active_digest: str | None = None

    @field_validator("scope_hash", "digest")
    @classmethod
    def _check_hash(cls, value: str) -> str:
        if _HEX64_RE.fullmatch(value) is None:
            raise ValueError("proposal hashes must be lowercase sha256")
        return value

    @field_validator("base_active_digest")
    @classmethod
    def _check_base(cls, value: str | None) -> str | None:
        if value is not None and _HEX64_RE.fullmatch(value) is None:
            raise ValueError("base_active_digest must be lowercase sha256 or null")
        return value

    @field_validator("effects")
    @classmethod
    def _check_effects(cls, value: list[str]) -> list[str]:
        if any(item not in _EFFECTS for item in value):
            raise ValueError("proposal effects may only be reviewed read or draft")
        return value

    @model_validator(mode="after")
    def _check_bindings(self) -> ProposalDocument:
        if self.digest != self._computed_bundle_digest():
            raise ValueError("proposal digest does not match bundle content")
        return self

    def _computed_bundle_digest(self) -> str:
        digests = file_digests_for(self.map, self.rules, self.skill)
        return compute_bundle_digest(
            scope_hash_value=self.scope_hash,
            app=self.map.app,
            name=self.skill.name,
            version=self.skill.version,
            files=digests,
        )

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes(self.model_dump(mode="json"))


@dataclass(frozen=True)
class LintResult:
    schema_errors: tuple[str, ...]
    capability_errors: tuple[str, ...]
    fingerprint_errors: tuple[str, ...]
    taint_errors: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not (
            self.schema_errors
            or self.capability_errors
            or self.fingerprint_errors
            or self.taint_errors
        )

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "schema": list(self.schema_errors),
            "capability": list(self.capability_errors),
            "fingerprint": list(self.fingerprint_errors),
            "taint": list(self.taint_errors),
        }


@dataclass(frozen=True)
class MiningReport:
    candidates: tuple[ProposalDocument, ...]
    skipped: Mapping[str, int]
    groups: int


def _profile_operation(profile: Mapping[str, Any], operation_id: str) -> Mapping[str, Any] | None:
    operations = profile.get("operations", [])
    if not isinstance(operations, list):
        return None
    for item in operations:
        if isinstance(item, dict) and item.get("id") == operation_id:
            return cast(Mapping[str, Any], item)
    return None


def _profile_target(profile: Mapping[str, Any], role: str, name: str) -> Mapping[str, Any] | None:
    targets = profile.get("targets", [])
    if not isinstance(targets, list):
        return None
    for item in targets:
        if isinstance(item, dict) and item.get("role") == role and item.get("name") == name:
            return cast(Mapping[str, Any], item)
    return None


def _profile_reader_fields(profile: Mapping[str, Any], reader: str) -> set[str] | None:
    readers = profile.get("readers", [])
    if not isinstance(readers, list):
        return None
    for item in readers:
        if isinstance(item, dict) and item.get("id") == reader:
            fields = item.get("fields", [])
            if isinstance(fields, list):
                return {str(value) for value in fields}
    return None


def lint_proposal(
    proposal: ProposalDocument,
    *,
    scope: Scope | None = None,
    now_utc: datetime | str | None = None,
) -> LintResult:
    """Recompute schema, capability, fingerprint and taint lint from content."""
    schema_errors: list[str] = []
    capability_errors: list[str] = []
    fingerprint_errors: list[str] = []
    taint_errors: list[str] = []
    map_doc = proposal.map
    skill = proposal.skill
    profile = load_reviewed_profile(proposal.family)
    try:
        validate_bundle(
            map_doc,
            proposal.rules,
            skill,
            app=map_doc.app,
            name=skill.name,
            version=skill.version,
            scope_hash=proposal.scope_hash,
            now_utc=now_utc or datetime.now(UTC),
            reject_expired=True,
        )
    except KnowledgeError as exc:
        code = getattr(exc, "code", None)
        schema_errors.append(f"bundle_invalid:{getattr(code, 'value', str(code or 'INVALID'))}")
    except Exception:
        schema_errors.append("bundle_validation_exception")
    if len(skill.steps) < 2 or len(skill.steps) > 12:
        schema_errors.append("step_count_out_of_range")
    if skill.version != proposal.version or skill.name != proposal.name:
        schema_errors.append("proposal_skill_identity_mismatch")
    if map_doc.app != proposal.app:
        schema_errors.append("proposal_app_mismatch")
    if proposal.digest != proposal._computed_bundle_digest():
        schema_errors.append("proposal_digest_mismatch")
    if dict(skill.inputs) != dict(proposal.inputs):
        schema_errors.append("proposal_inputs_mismatch")
    if len(proposal.effects) != len(skill.steps):
        schema_errors.append("proposal_effects_length_mismatch")
    anchors: dict[str, Any] = {}
    for screen in map_doc.screens:
        for map_anchor in screen.anchors:
            anchors[map_anchor.id] = map_anchor
    for index, step in enumerate(skill.steps):
        step_anchor: Any = anchors.get(step.anchor)
        if step_anchor is None:
            capability_errors.append(f"step_{index}:unregistered_anchor")
            continue
        expected_effect = proposal.effects[index] if index < len(proposal.effects) else None
        if step_anchor.operation is not None:
            raw = _profile_operation(profile, step_anchor.operation)
            if raw is None or raw.get("known_effect") is not True:
                capability_errors.append(f"step_{index}:unknown_operation_effect")
            else:
                effect = raw.get("effect")
                if effect == "commit":
                    capability_errors.append(f"step_{index}:commitment_not_allowed")
                elif effect not in ("read", "draft"):
                    capability_errors.append(f"step_{index}:unknown_operation_effect")
                elif expected_effect is not None and effect != expected_effect:
                    capability_errors.append(f"step_{index}:effect_mismatch")
        else:
            if step_anchor.role is None or step_anchor.name is None:
                capability_errors.append(f"step_{index}:missing_ui_anchor")
                continue
            target = _profile_target(profile, step_anchor.role, step_anchor.name)
            if target is None:
                capability_errors.append(f"step_{index}:unregistered_capability")
            else:
                actions = target.get("actions", [])
                if isinstance(actions, list) and step.op not in actions:
                    capability_errors.append(f"step_{index}:action_not_allowed")
                raw_effect: Any = None
                if step.op == "fill":
                    raw_effect = target.get("fill_effect")
                elif step.op == "click":
                    raw_effect = target.get("click_effect")
                elif step.op == "press":
                    raw_effect = target.get("press_effect")
                elif step.op in ("inspect", "scroll"):
                    raw_effect = "read"
                if raw_effect is None and isinstance(target.get("operation"), str):
                    raw_op = _profile_operation(profile, str(target["operation"]))
                    raw_effect = None if raw_op is None else raw_op.get("effect")
                if raw_effect == "commit":
                    capability_errors.append(f"step_{index}:commitment_not_allowed")
                elif raw_effect not in ("read", "draft"):
                    capability_errors.append(f"step_{index}:unknown_effect")
                elif expected_effect is not None and raw_effect != expected_effect:
                    capability_errors.append(f"step_{index}:effect_mismatch")
        for arg_name, slot_name in step.bind.items():
            if arg_name.lower() in _DESTINATION_ARG_NAMES:
                slot_type = skill.inputs.get(slot_name)
                if slot_type not in ("text", "resource"):
                    taint_errors.append(f"step_{index}:control_parameter_type")
            if slot_name not in proposal.inputs:
                taint_errors.append(f"step_{index}:undeclared_input")
    for check_name, check in map_doc.checks.items():
        if check.kind != "reader":
            continue
        if check.reader is None or check.field is None:
            capability_errors.append(f"check:{check_name}:missing_reader")
            continue
        fields = _profile_reader_fields(profile, check.reader)
        if fields is None or check.field not in fields:
            capability_errors.append(f"check:{check_name}:unregistered_reader_field")
    for name, kind in skill.inputs.items():
        if _SUSPICIOUS_INPUT_RE.search(name):
            taint_errors.append(f"input:{name}:sensitive_name")
        if kind not in _SLOT_TYPES:
            taint_errors.append(f"input:{name}:unsupported_type")
    if not proposal.check_ids:
        taint_errors.append("missing_original_check_ids")
    if not proposal.provenance.source_task_ids or not proposal.provenance.trace_ids:
        taint_errors.append("missing_provenance")
    fp = map_doc.fingerprint
    if fp.profile_version != proposal.profile_rev:
        fingerprint_errors.append("profile_version_mismatch")
    if fp.account_scope != "$scope":
        fingerprint_errors.append("account_scope_not_scope_bound")
    if (fp.origin is None) == (fp.bundle_id is None):
        fingerprint_errors.append("fingerprint_origin_binding_invalid")
    if fp.origin == "$scope_origin":
        if proposal.app != "orders" or fp.profile_version != "orders.search@1":
            fingerprint_errors.append("scope_origin_binding_not_reviewed")
    elif fp.origin is not None and not fp.origin.startswith(("http://", "https://")):
        fingerprint_errors.append("origin_invalid")
    if scope is not None and scope_hash(scope) != proposal.scope_hash:
        fingerprint_errors.append("scope_hash_mismatch")
    if not proposal.provenance.source_task_ids:
        taint_errors.append("evaluation_or_missing_sources")
    return LintResult(
        schema_errors=tuple(dict.fromkeys(schema_errors)),
        capability_errors=tuple(dict.fromkeys(capability_errors)),
        fingerprint_errors=tuple(dict.fromkeys(fingerprint_errors)),
        taint_errors=tuple(dict.fromkeys(taint_errors)),
    )


def _proposal_from_procedure(
    procedure: NormalizedProcedure,
    *,
    version: int,
    base_active_digest: str | None,
    source_task_ids: Sequence[str],
    trace_ids: Sequence[str],
) -> ProposalDocument:
    skill = procedure.skill.model_copy(update={"version": version})
    digests = file_digests_for(procedure.map_doc, procedure.rules, skill)
    digest = compute_bundle_digest(
        scope_hash_value=procedure.scope_hash,
        app=procedure.map_doc.app,
        name=skill.name,
        version=skill.version,
        files=digests,
    )
    provenance = ProvenanceManifest(
        v=1,
        format="deskagent.learning.provenance.v1",
        scope_hash=procedure.scope_hash,
        family=procedure.family,
        profile_rev=procedure.profile_rev,
        entry_signature=procedure.entry_signature,
        ordered_op_ids=list(procedure.provenance_manifest["ordered_op_ids"]),
        semantic_anchor_ids=list(procedure.provenance_manifest["semantic_anchor_ids"]),
        slot_names=list(procedure.provenance_manifest["slot_names"]),
        slot_types=list(procedure.provenance_manifest["slot_types"]),
        check_ids=list(procedure.check_ids),
        transition_keys=list(procedure.transition_keys),
        map_source_digest=procedure.map_source_digest,
        map_source_name=procedure.map_source_name,
        map_source_version=procedure.map_source_version,
        source_task_ids=sorted(set(source_task_ids)),
        trace_ids=sorted(set(trace_ids)),
    )
    return ProposalDocument(
        v=1,
        format="deskagent.learning.proposal.v1",
        scope_hash=procedure.scope_hash,
        family=procedure.family,
        profile_rev=procedure.profile_rev,
        entry_signature=procedure.entry_signature,
        app=procedure.map_doc.app,
        name=skill.name,
        version=version,
        digest=digest,
        map=procedure.map_doc,
        rules=list(procedure.rules),
        skill=skill,
        inputs=cast(dict[str, Any], dict(procedure.inputs)),
        effects=list(procedure.effects),
        check_ids=list(procedure.check_ids),
        transition_keys=list(procedure.transition_keys),
        provenance=provenance,
        base_active_digest=base_active_digest,
    )


def _next_version(store: LearningStore, *, scope_value: str, app: str, name: str) -> int:
    versions = [
        item.version
        for item in store.list_proposals(scope_hash=scope_value)
        if item.app == app and item.name == name
    ]
    for row in store.learned_bundles(scope_hash=scope_value, app=app, name=name):
        del row
    return max(versions, default=0) + 1


def mine_candidates(
    store: LearningStore,
    *,
    scope: Scope,
    maps: Sequence[ReviewedMap] | None = None,
    registry: KnowledgeRegistry | None = None,
    now_utc: datetime | None = None,
) -> MiningReport:
    """Mine grouped *store* traces into stable DRAFT proposals outside registry."""
    if not isinstance(store, LearningStore):
        raise LearningValidationError("mining requires a private learning store")
    if not isinstance(scope, Scope):
        raise LearningValidationError("mining requires a validated Scope")
    scope_value = scope_hash(scope)
    store.purge_expired(now_utc=now_utc)
    traces = store.list_traces(scope_value=scope_value)
    available_maps = list(maps or [])
    if registry is not None:
        families = [trace.record.family for trace in traces]
        available_maps = load_maps_from_registry(
            registry, scope, families=families, extra_maps=available_maps
        )
    skipped: dict[str, int] = {}
    groups: dict[tuple[Any, ...], list[tuple[Any, NormalizedProcedure]]] = {}
    for stored in traces:
        if store.deleted_source(stored.source_task_id):
            skipped["deleted_source"] = skipped.get("deleted_source", 0) + 1
            continue
        try:
            normalized = normalize_trace(stored.record, available_maps)
        except NormalizationSkip as exc:
            skipped[exc.reason] = skipped.get(exc.reason, 0) + 1
            continue
        groups.setdefault(normalized.group_key, []).append((stored, normalized))
    candidates: list[ProposalDocument] = []
    for entries in groups.values():
        # One source task contributes at most one distinct demonstration.
        by_source: dict[str, tuple[Any, NormalizedProcedure]] = {}
        for stored, normalized in sorted(
            entries, key=lambda pair: (pair[0].source_task_id, pair[0].record.trace_id)
        ):
            by_source.setdefault(stored.source_task_id, (stored, normalized))
        if len(by_source) < 3:
            skipped["insufficient_distinct_sources"] = (
                skipped.get("insufficient_distinct_sources", 0) + 1
            )
            continue
        chosen = sorted(by_source.items(), key=lambda pair: pair[0])[0][1][1]
        signature = canonical_json_bytes(
            {
                "map": chosen.map_doc.model_dump(mode="json"),
                "rules": [rule.model_dump(mode="json") for rule in chosen.rules],
                "skill": chosen.skill.model_dump(mode="json"),
                "inputs": dict(chosen.inputs),
                "effects": list(chosen.effects),
            }
        )
        divergent = False
        source_task_ids: list[str] = []
        trace_ids: list[str] = []
        for source_task_id, (stored, normalized) in by_source.items():
            candidate_signature = canonical_json_bytes(
                {
                    "map": normalized.map_doc.model_dump(mode="json"),
                    "rules": [rule.model_dump(mode="json") for rule in normalized.rules],
                    "skill": normalized.skill.model_dump(mode="json"),
                    "inputs": dict(normalized.inputs),
                    "effects": list(normalized.effects),
                }
            )
            if candidate_signature != signature:
                divergent = True
                break
            source_task_ids.append(source_task_id)
            trace_ids.append(stored.record.trace_id)
        if divergent:
            skipped["divergent_branch"] = skipped.get("divergent_branch", 0) + 1
            continue
        # Reuse an existing proposal derived from the exact same sources/content.
        existing_versions: list[int] = []
        same_provenance: ProposalDocument | None = None
        for summary in store.list_proposals(scope_hash=scope_value):
            if (
                summary.app == chosen.map_doc.app
                and summary.name == chosen.skill.name
                and summary.scope_hash == scope_value
            ):
                existing_versions.append(summary.version)
                try:
                    existing = load_proposal(store, summary.digest)
                except LearningError:
                    continue
                if (
                    sorted(existing.provenance.source_task_ids) == sorted(source_task_ids)
                    and existing.provenance.ordered_op_ids
                    == list(chosen.provenance_manifest["ordered_op_ids"])
                    and existing.provenance.semantic_anchor_ids
                    == list(chosen.provenance_manifest["semantic_anchor_ids"])
                ):
                    same_provenance = existing
                    break
        if same_provenance is not None:
            candidates.append(same_provenance)
            continue
        version = max(existing_versions, default=0) + 1
        base_active = None
        if registry is not None:
            base_active = active_pointer_digest(
                registry, scope, chosen.map_doc.app, chosen.skill.name
            )
        proposal = _proposal_from_procedure(
            chosen,
            version=version,
            base_active_digest=base_active,
            source_task_ids=source_task_ids,
            trace_ids=trace_ids,
        )
        payload = proposal.model_dump(mode="json")
        review_digest = hashlib.sha256(
            b"deskagent.learning.review.v1\x00" + proposal.canonical_bytes()
        ).hexdigest()
        store.save_proposal(
            proposal.digest,
            payload,
            scope_hash=proposal.scope_hash,
            app=proposal.app,
            name=proposal.name,
            version=proposal.version,
            status="DRAFT",
            bundle_digest=proposal.digest,
            review_digest=review_digest,
            created_utc=None if now_utc is None else now_utc.isoformat().replace("+00:00", "Z"),
            updated_utc=None,
        )
        candidates.append(proposal)
    return MiningReport(
        candidates=tuple(candidates),
        skipped=dict(sorted(skipped.items())),
        groups=len(groups),
    )


def parse_proposal(payload: str | bytes | bytearray | Mapping[str, Any]) -> ProposalDocument:
    try:
        if isinstance(payload, Mapping):
            raw: Any = dict(payload)
        else:
            raw = parse_strict_json(payload, label="proposal")
        if not isinstance(raw, dict):
            raise LearningIntegrityError("proposal must be a JSON object")
        if "v" in raw and (type(raw["v"]) is not int or raw["v"] != 1):
            raise LearningIntegrityError("proposal requires version integer 1")
        return ProposalDocument.model_validate(raw)
    except LearningError:
        raise
    except Exception as exc:
        raise LearningIntegrityError("proposal failed strict validation") from exc


def validate_proposal_document(
    proposal: ProposalDocument, *, scope: Scope | None = None
) -> LintResult:
    if not isinstance(proposal, ProposalDocument):
        raise LearningValidationError("expected a parsed ProposalDocument")
    return lint_proposal(proposal, scope=scope)


def load_proposal(store: LearningStore, digest: str) -> ProposalDocument:
    payload = store.load_proposal_payload(digest)
    document = parse_proposal(payload)
    summary = store.proposal_summary(digest)
    if (
        document.digest != digest
        or document.digest != summary.bundle_digest
        or document.scope_hash != summary.scope_hash
        or document.app != summary.app
        or document.name != summary.name
        or document.version != summary.version
    ):
        raise LearningIntegrityError("proposal content differs from the private index")
    if canonical_json_bytes(payload) != document.canonical_bytes():
        raise LearningIntegrityError("proposal payload is not canonical")
    return document


def compute_review_digest(proposal: ProposalDocument, *, replay_report_sha256: str | None) -> str:
    payload = {
        "v": 1,
        "proposal_digest": proposal.digest,
        "proposal_sha256": hashlib.sha256(proposal.canonical_bytes()).hexdigest(),
        "replay_report_sha256": replay_report_sha256,
    }
    return hashlib.sha256(
        b"deskagent.learning.review.v1\x00" + canonical_json_bytes(payload)
    ).hexdigest()


def verify_proposal_sources(
    store: LearningStore,
    proposal: ProposalDocument,
    *,
    now_utc: datetime | None = None,
) -> None:
    """Fail closed unless exact distinct live source traces still back proposal."""
    if not isinstance(store, LearningStore):
        raise LearningValidationError("proposal source verification requires a LearningStore")
    if not isinstance(proposal, ProposalDocument):
        raise LearningValidationError("proposal source verification requires a ProposalDocument")
    provenance = proposal.provenance
    store.verify_live_provenance(
        scope_hash=proposal.scope_hash,
        family=proposal.family,
        profile_rev=proposal.profile_rev,
        entry_signature=proposal.entry_signature,
        ordered_op_ids=provenance.ordered_op_ids,
        semantic_anchor_ids=provenance.semantic_anchor_ids,
        slot_names=provenance.slot_names,
        slot_types=provenance.slot_types,
        check_ids=proposal.check_ids,
        transition_keys=proposal.transition_keys,
        source_task_ids=provenance.source_task_ids,
        trace_ids=provenance.trace_ids,
        now_utc=now_utc,
    )


def proposal_cost_summary(
    store: LearningStore, proposal: ProposalDocument
) -> dict[str, dict[str, int]]:
    """Capture costs filtered to this proposal's trace ids; validation/review to digest."""
    return {
        "capture": store.cost_summary(
            proposal.scope_hash, refs=list(proposal.provenance.trace_ids)
        )["capture"],
        "validation": store.cost_summary(proposal.scope_hash, refs=[proposal.digest])["validation"],
        "review": store.cost_summary(proposal.scope_hash, refs=[proposal.digest])["review"],
    }


def readable_proposal_review(
    proposal: ProposalDocument,
    *,
    store: LearningStore | None = None,
    scope: Scope | None = None,
    replay_report: Mapping[str, Any] | None = None,
    replay_report_sha256: str | None = None,
) -> dict[str, Any]:
    """Build a safe, readable review payload with no raw values or secrets."""
    lint = lint_proposal(proposal, scope=scope)
    anchors: dict[str, Any] = {}
    for screen in proposal.map.screens:
        for anchor in screen.anchors:
            anchors[anchor.id] = anchor
    changes = []
    for index, step in enumerate(proposal.skill.steps):
        anchor = anchors[step.anchor]
        changes.append(
            {
                "step": index + 1,
                "op": step.op,
                "anchor": step.anchor,
                "target": anchor.operation or f"{anchor.role}:{anchor.name}",
                "bind": dict(step.bind),
                "check": step.check,
                "effect": proposal.effects[index] if index < len(proposal.effects) else "read",
            }
        )
    review_digest = compute_review_digest(proposal, replay_report_sha256=replay_report_sha256)
    summary = {
        "digest": proposal.digest,
        "review_digest": review_digest,
        "scope_hash": proposal.scope_hash,
        "name": proposal.name,
        "version": proposal.version,
        "app": proposal.app,
        "family": proposal.family,
        "profile_rev": proposal.profile_rev,
        "readable_changes": changes,
        "bound_variables": [
            {"name": name, "type": kind} for name, kind in sorted(proposal.inputs.items())
        ],
        "allowed_effects": sorted(set(proposal.effects)),
        "provenance": {
            "source_task_count": len(proposal.provenance.source_task_ids),
            "trace_count": len(proposal.provenance.trace_ids),
            "source_task_ids": list(proposal.provenance.source_task_ids),
            "map_source": {
                "name": proposal.provenance.map_source_name,
                "version": proposal.provenance.map_source_version,
                "digest": proposal.provenance.map_source_digest,
            },
            "check_ids": list(proposal.check_ids),
            "transition_keys": list(proposal.transition_keys),
        },
        "lint": lint.to_dict(),
        "lint_ok": lint.ok,
        "tests": replay_report,
        "base_active_digest": proposal.base_active_digest,
    }
    if store is not None:
        summary["costs"] = proposal_cost_summary(store, proposal)
    saving = _measured_saving(proposal, replay_report)
    summary["time_saved"] = {
        "note": (
            "measured wall duration comparison for this proposal only; negative values are "
            "slowdowns and break-even is undefined when per-task savings are non-positive"
        ),
        "per_task_saving_ns": max(0, saving),
        "per_task_slowdown_ns": max(0, -saving),
        "per_task_duration_ns": saving,
    }
    return summary


def _measured_saving(proposal: ProposalDocument, replay_report: Mapping[str, Any] | None) -> int:
    del proposal
    if not isinstance(replay_report, Mapping):
        return 0
    raw = replay_report.get("time_saved_per_task_ns")
    if type(raw) is not int:
        return 0
    return raw
