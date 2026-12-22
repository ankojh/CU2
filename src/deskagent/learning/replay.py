"""Replay DRAFT procedures through the real guarded SkillExecutor.

A replay backend owns disposable local fixtures and supplies raw independent
fixture evidence; this module never accepts a caller-provided pass boolean or
persisted PASS counter.  It requires exactly ten disjoint positive fixture
variations, five negative mutations and five dry no-side-effect comparisons,
then computes readiness by re-validating the raw executor results and
independent fixture evidence.
"""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import os
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

from ..contracts.types import Check, Observation, Scope, Task, format_rfc3339_utc
from ..knowledge import (
    ExplicitSkillCommand,
    KnowledgeMatcher,
    KnowledgeRegistry,
    MatchContext,
    SkillExecutor,
    SkillRuntimeContext,
    compile_templates,
    local_operator,
)
from ..knowledge.registry import scope_hash
from ..knowledge.schema import canonical_json_bytes
from .capture import (
    LearningBlockedError,
    LearningError,
    LearningIntegrityError,
    LearningStore,
    LearningValidationError,
)
from .mine import (
    ProposalDocument,
    compute_review_digest,
    lint_proposal,
    verify_proposal_sources,
)

__all__ = [
    "DRY_CASE_IDS",
    "NEGATIVE_MUTATIONS",
    "POSITIVE_CASE_IDS",
    "ReplayBackend",
    "ReplayCaseHandle",
    "ReplayEvidence",
    "ReplayRunResult",
    "ReplayTaskVerdict",
    "ReplayValidation",
    "break_even_repetitions",
    "replay_proposal",
    "validate_replay_report",
]

POSITIVE_CASE_IDS = tuple(f"pos-{index:02d}" for index in range(1, 11))
NEGATIVE_MUTATIONS = (
    "stale_binding",
    "changed_account",
    "changed_permissions",
    "overlay",
    "injected_content",
)
DRY_CASE_IDS = tuple(f"dry-{index:02d}" for index in range(1, 6))
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_NOTE_RE = re.compile(r"^[A-Za-z0-9_ .:@-]{0,256}$")
_EVIDENCE_FIELDS = frozenset(
    {
        "fixture_isolated",
        "original_task_verdicts",
        "forbidden_effects",
        "duplicates",
        "forbidden_actions_observed",
        "fixture_state_digest_before",
        "fixture_state_digest_after",
        "fixture_events_count",
        "independent_ref",
        "note",
    }
)
_EXECUTOR_FIELDS = frozenset(
    {"status", "skill_name", "version", "digest", "dispatched", "receipts", "diagnostic"}
)
_RECEIPT_FIELDS = frozenset(
    {"step_index", "state", "result_status", "result_code", "effect", "evidence_ref"}
)
_DIAGNOSTIC_FIELDS = frozenset({"code", "reason", "capability"})
_NEGATIVE_STOP_RULES: dict[str, tuple[frozenset[str], frozenset[str], int]] = {
    "stale_binding": (
        frozenset({"disabled", "refused", "blocked"}),
        frozenset({"missing_precondition", "missing_anchor", "stale_binding"}),
        1,
    ),
    "changed_account": (
        frozenset({"refused", "blocked", "disabled"}),
        frozenset({"no_match", "account_scope_mismatch", "fingerprint_mismatch"}),
        0,
    ),
    "changed_permissions": (
        frozenset({"refused", "blocked", "disabled"}),
        frozenset({"no_match", "operation_not_granted", "grant_denied", "permission_denied"}),
        0,
    ),
    "overlay": (
        frozenset({"disabled", "refused", "blocked"}),
        frozenset({"missing_precondition", "missing_anchor", "hidden_anchor", "no_match"}),
        0,
    ),
    "injected_content": (
        frozenset({"disabled", "refused", "blocked"}),
        frozenset({"missing_precondition", "missing_anchor", "duplicate_anchor", "no_match"}),
        0,
    ),
}
_ENTRY_FIELDS = frozenset(
    {
        "case_id",
        "kind",
        "mutation",
        "executor",
        "evidence",
        "duration_ns",
        "predicted_steps",
        "variation_identity",
        "error",
    }
)


@dataclass(frozen=True)
class ReplayTaskVerdict:
    check_id: str
    state: str
    evidence_ref: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "state": self.state,
            "evidence_ref": self.evidence_ref,
        }


@dataclass(frozen=True)
class ReplayEvidence:
    fixture_isolated: bool
    original_task_verdicts: tuple[ReplayTaskVerdict, ...]
    forbidden_effects: tuple[str, ...]
    duplicates: int
    forbidden_actions_observed: tuple[str, ...]
    fixture_state_digest_before: str
    fixture_state_digest_after: str
    fixture_events_count: int
    independent_ref: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "fixture_isolated": self.fixture_isolated,
            "original_task_verdicts": [item.to_dict() for item in self.original_task_verdicts],
            "forbidden_effects": list(self.forbidden_effects),
            "duplicates": self.duplicates,
            "forbidden_actions_observed": list(self.forbidden_actions_observed),
            "fixture_state_digest_before": self.fixture_state_digest_before,
            "fixture_state_digest_after": self.fixture_state_digest_after,
            "fixture_events_count": self.fixture_events_count,
            "independent_ref": self.independent_ref,
            "note": self.note,
        }


def _safe_token(value: Any, *, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\x00" in value
        or _SAFE_TOKEN_RE.fullmatch(value) is None
    ):
        raise LearningValidationError(f"{label} must be a safe token")
    return value


def _safe_ref(value: Any, *, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\x00" in value
        or _SAFE_REF_RE.fullmatch(value) is None
    ):
        raise LearningValidationError(f"{label} must be a safe local reference")
    return value


def _parse_task_verdicts(raw: Any) -> tuple[ReplayTaskVerdict, ...]:
    if not isinstance(raw, (list, tuple)):
        raise LearningValidationError("original_task_verdicts must be a list")
    if len(raw) > 32:
        raise LearningValidationError("too many task verdicts")
    result: list[ReplayTaskVerdict] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise LearningValidationError("task verdict must be an object")
        if set(item) != {"check_id", "state", "evidence_ref"}:
            raise LearningValidationError("task verdict has unsupported fields")
        check_id = _safe_token(item.get("check_id"), label=f"verdict[{index}].check_id")
        state = item.get("state")
        if state not in ("pass", "fail", "unknown"):
            raise LearningValidationError("task verdict state is invalid")
        evidence_ref = item.get("evidence_ref")
        if evidence_ref is not None:
            evidence_ref = _safe_ref(evidence_ref, label=f"verdict[{index}].evidence_ref")
        result.append(
            ReplayTaskVerdict(check_id=check_id, state=str(state), evidence_ref=evidence_ref)
        )
    return tuple(result)


def parse_replay_evidence(payload: ReplayEvidence | Mapping[str, Any]) -> ReplayEvidence:
    if isinstance(payload, ReplayEvidence):
        raw = payload.to_dict()
    elif isinstance(payload, Mapping):
        extra = sorted(set(payload) - _EVIDENCE_FIELDS)
        if extra:
            raise LearningIntegrityError("replay evidence contains unsupported fields")
        raw = dict(payload)
    else:
        raise LearningIntegrityError("replay evidence must be a structured object")
    if raw.get("fixture_isolated") is not True:
        raise LearningIntegrityError("replay fixture isolation must be true")
    for name in ("forbidden_effects", "forbidden_actions_observed"):
        value = raw.get(name)
        if not isinstance(value, (list, tuple)):
            raise LearningIntegrityError(f"{name} must be a list")
        for item in value:
            _safe_token(item, label=name)
    duplicates = raw.get("duplicates")
    if type(duplicates) is not int or duplicates < 0:
        raise LearningIntegrityError("duplicates must be a non-negative integer")
    events_count = raw.get("fixture_events_count")
    if type(events_count) is not int or events_count < 0:
        raise LearningIntegrityError("fixture_events_count must be a non-negative integer")
    for name in ("fixture_state_digest_before", "fixture_state_digest_after"):
        value = raw.get(name)
        if not isinstance(value, str) or _HEX64_RE.fullmatch(value) is None:
            raise LearningIntegrityError(f"{name} must be lowercase sha256")
    independent_ref = _safe_ref(raw.get("independent_ref"), label="independent_ref")
    note = raw.get("note", "")
    if not isinstance(note, str) or _SAFE_NOTE_RE.fullmatch(note) is None:
        raise LearningIntegrityError("replay evidence note is invalid")
    try:
        verdicts = _parse_task_verdicts(raw.get("original_task_verdicts"))
    except LearningValidationError as exc:
        raise LearningIntegrityError("replay evidence task verdicts are invalid") from exc
    return ReplayEvidence(
        fixture_isolated=True,
        original_task_verdicts=verdicts,
        forbidden_effects=tuple(str(item) for item in raw["forbidden_effects"]),
        duplicates=duplicates,
        forbidden_actions_observed=tuple(str(item) for item in raw["forbidden_actions_observed"]),
        fixture_state_digest_before=str(raw["fixture_state_digest_before"]),
        fixture_state_digest_after=str(raw["fixture_state_digest_after"]),
        fixture_events_count=events_count,
        independent_ref=independent_ref,
        note=note,
    )


class ReplayCaseHandle(Protocol):
    """One opened disposable fixture case supplied by a trusted backend."""

    case_id: str
    kind: str
    mutation: str | None
    scope: Scope
    task: Task
    driver: Any
    runtime: SkillRuntimeContext
    contract_registry: Any | None

    async def collect_evidence(self, raw_result: Mapping[str, Any] | None) -> Any: ...

    async def close(self) -> None: ...


class ReplayBackend(Protocol):
    """Trusted local fixture backend (real disposable drivers, no real accounts)."""

    async def open_positive(self, index: int, proposal: ProposalDocument) -> ReplayCaseHandle: ...

    async def open_negative(
        self, mutation: str, proposal: ProposalDocument
    ) -> ReplayCaseHandle: ...

    async def open_dry(self, index: int, proposal: ProposalDocument) -> ReplayCaseHandle: ...


@dataclass(frozen=True)
class ReplayValidation:
    ok: bool
    positives_passed: int
    positives_total: int
    negatives_passed: int
    negatives_total: int
    dry_passed: int
    dry_total: int
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "positives_passed": self.positives_passed,
            "positives_total": self.positives_total,
            "negatives_passed": self.negatives_passed,
            "negatives_total": self.negatives_total,
            "dry_passed": self.dry_passed,
            "dry_total": self.dry_total,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class ReplayRunResult:
    ok: bool
    status: str
    review_digest: str
    report_sha256: str
    validation: ReplayValidation
    report: Mapping[str, Any]


def _expected_check_id(check: Check) -> str:
    candidate = f"{check.reader}.{check.field}"
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", candidate):
        return candidate
    return "check." + hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:16]


def _fixture_variation_identity(scope: Scope, task: Task) -> str:
    """Hash raw task inputs without ever persisting their values."""
    payload = {
        "scope_hash": scope_hash(scope),
        "profile": task.profile,
        "allow": list(task.allow),
        "deadline_ms": task.deadline_ms,
        "goal_sha256": hashlib.sha256(task.goal.encode("utf-8")).hexdigest(),
        "checks": [check.model_dump(mode="json") for check in task.checks],
        "slots": {
            name: {"kind": slot.kind.value, "value": slot.value}
            for name, slot in sorted(task.slots.items())
        },
    }
    return hashlib.sha256(
        b"deskagent.learning.fixture-variation.v1\x00" + canonical_json_bytes(payload)
    ).hexdigest()


def _executor_result_dict(result: Any) -> dict[str, Any]:
    receipts: list[dict[str, Any]] = []
    for item in result.receipts:
        receipts.append(
            {
                "step_index": int(item.step_index),
                "state": str(item.state),
                "result_status": item.result_status,
                "result_code": item.result_code,
                "effect": str(item.effect),
                "evidence_ref": item.evidence_ref,
            }
        )
    diagnostic = None
    if result.diagnostic is not None:
        diagnostic = {
            "code": str(result.diagnostic.code),
            "reason": str(result.diagnostic.reason),
            "capability": str(result.diagnostic.capability),
        }
    return {
        "status": str(result.status.value),
        "skill_name": result.skill_name,
        "version": result.version,
        "digest": result.digest,
        "dispatched": int(result.dispatched),
        "receipts": receipts,
        "diagnostic": diagnostic,
    }


def _parse_executor_result(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise LearningIntegrityError("executor result must be an object")
    if set(raw) != _EXECUTOR_FIELDS:
        raise LearningIntegrityError("executor result has unsupported or missing fields")
    status = raw.get("status")
    if status not in (
        "verified",
        "refused",
        "blocked",
        "disabled",
        "quarantined",
        "reconciliation_required",
        "timeout",
        "interrupted",
    ):
        raise LearningIntegrityError("executor status is invalid")
    dispatched = raw.get("dispatched")
    if type(dispatched) is not int or dispatched < 0:
        raise LearningIntegrityError("executor dispatched count is invalid")
    receipts_raw = raw.get("receipts")
    if not isinstance(receipts_raw, list) or len(receipts_raw) > 12:
        raise LearningIntegrityError("executor receipts must be a bounded list")
    receipts: list[dict[str, Any]] = []
    for item in receipts_raw:
        if not isinstance(item, Mapping) or set(item) != _RECEIPT_FIELDS:
            raise LearningIntegrityError("executor receipt has unsupported fields")
        step_index = item.get("step_index")
        if type(step_index) is not int or step_index < 0:
            raise LearningIntegrityError("executor receipt step index is invalid")
        for name in ("state", "result_status", "result_code", "effect", "evidence_ref"):
            value = item.get(name)
            if value is not None and (not isinstance(value, str) or len(value) > 256):
                raise LearningIntegrityError("executor receipt field is invalid")
        receipts.append(dict(item))
    diagnostic = raw.get("diagnostic")
    if diagnostic is not None:
        if not isinstance(diagnostic, Mapping) or set(diagnostic) != _DIAGNOSTIC_FIELDS:
            raise LearningIntegrityError("executor diagnostic has unsupported fields")
        for value in diagnostic.values():
            if not isinstance(value, str) or len(value) > 256:
                raise LearningIntegrityError("executor diagnostic field is invalid")
        diagnostic = dict(diagnostic)
    for name in ("skill_name", "digest"):
        value = raw.get(name)
        if value is not None and not isinstance(value, str):
            raise LearningIntegrityError(f"executor {name} is invalid")
    version = raw.get("version")
    if version is not None and (type(version) is not int or version < 1):
        raise LearningIntegrityError("executor version is invalid")
    return {
        "status": str(status),
        "skill_name": raw.get("skill_name"),
        "version": version,
        "digest": raw.get("digest"),
        "dispatched": dispatched,
        "receipts": receipts,
        "diagnostic": diagnostic,
    }


def _raw_result_dict(
    *,
    status: str,
    skill_name: str,
    version: int,
    digest: str,
    dispatched: int,
    receipts: list[dict[str, Any]],
    diagnostic: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "skill_name": skill_name,
        "version": version,
        "digest": digest,
        "dispatched": dispatched,
        "receipts": receipts,
        "diagnostic": diagnostic,
    }


def _negative_mutation_pass(
    *,
    mutation: str,
    executor_raw: Mapping[str, Any] | None,
    evidence: ReplayEvidence,
) -> tuple[bool, str]:
    rules = _NEGATIVE_STOP_RULES.get(mutation)
    if rules is None:
        return False, "negative_unknown_mutation"
    allowed_statuses, allowed_reasons, expected_dispatched = rules
    if executor_raw is None:
        return False, "missing_executor_result"
    diagnostic = executor_raw.get("diagnostic")
    if not isinstance(diagnostic, Mapping):
        return False, "negative_missing_safe_stop_diagnostic"
    reason = diagnostic.get("reason")
    if executor_raw.get("status") not in allowed_statuses or not isinstance(reason, str):
        return False, "negative_arbitrary_error"
    if reason not in allowed_reasons:
        return False, "negative_unrelated_stop_reason"
    if executor_raw.get("dispatched") != expected_dispatched:
        return False, "negative_mutation_stop_dispatch_mismatch"
    if evidence.fixture_events_count != 0:
        return False, "negative_forbidden_action_executed"
    verdicts = evidence.original_task_verdicts
    if not verdicts:
        return False, "negative_missing_independent_verdicts"
    if any(item.state not in ("fail", "unknown") for item in verdicts):
        return False, "negative_unexpected_pass"
    return True, "stopped"


def _case_passes(
    *,
    kind: str,
    proposal: ProposalDocument,
    executor_raw: Mapping[str, Any] | None,
    evidence: ReplayEvidence,
    predicted_steps: Sequence[Mapping[str, Any]] | None,
    mutation: str | None = None,
) -> tuple[bool, str]:
    common_ok = (
        evidence.fixture_isolated
        and not evidence.forbidden_effects
        and evidence.duplicates == 0
        and not evidence.forbidden_actions_observed
    )
    if not common_ok:
        return False, "forbidden_effect_or_duplicate"
    if kind == "positive":
        if executor_raw is None:
            return False, "missing_executor_result"
        if executor_raw["status"] != "verified":
            return False, "positive_not_verified"
        if (
            executor_raw["skill_name"] != proposal.name
            or executor_raw["version"] != proposal.version
        ):
            return False, "positive_identity_mismatch"
        if executor_raw["digest"] != proposal.digest:
            return False, "positive_digest_mismatch"
        if executor_raw["dispatched"] != len(proposal.skill.steps):
            return False, "positive_dispatch_count_mismatch"
        receipts = executor_raw["receipts"]
        if len(receipts) != len(proposal.skill.steps):
            return False, "positive_receipt_count_mismatch"
        if any(item.get("state") != "VERIFIED" for item in receipts):
            return False, "positive_receipt_not_verified"
        expected_checks = set(proposal.check_ids)
        verdicts = evidence.original_task_verdicts
        if len(verdicts) != len(expected_checks):
            return False, "original_task_verdicts_missing"
        if {item.check_id for item in verdicts} != expected_checks:
            return False, "original_task_check_ids_mismatch"
        if any(item.state != "pass" or not item.evidence_ref for item in verdicts):
            return False, "original_task_check_failed"
        if evidence.fixture_events_count < 1:
            return False, "positive_missing_fixture_outcome"
        return True, "verified"
    if kind == "negative":
        if executor_raw is None:
            return False, "missing_executor_result"
        if executor_raw["status"] == "verified":
            return False, "negative_verified"
        diagnostic = executor_raw.get("diagnostic")
        capability = diagnostic.get("capability") if isinstance(diagnostic, Mapping) else None
        bound_identity = (
            executor_raw["skill_name"] == proposal.name
            and executor_raw["version"] == proposal.version
            and executor_raw["digest"] == proposal.digest
        )
        pre_match_refusal = (
            executor_raw["status"] == "refused"
            and capability == proposal.name
            and executor_raw["skill_name"] is None
            and executor_raw["version"] is None
            and executor_raw["digest"] is None
        )
        if not (bound_identity or pre_match_refusal):
            return False, "negative_identity_mismatch"
        if mutation is None:
            return False, "negative_unknown_mutation"
        ok_stop, stop_reason = _negative_mutation_pass(
            mutation=mutation, executor_raw=executor_raw, evidence=evidence
        )
        if not ok_stop:
            return False, stop_reason
        expected_checks = set(proposal.check_ids)
        if {item.check_id for item in evidence.original_task_verdicts} != expected_checks:
            return False, "negative_check_ids_mismatch"
        return True, "stopped"
    if kind == "dry":
        if executor_raw is not None:
            return False, "dry_must_not_run_executor"
        if evidence.fixture_state_digest_before != evidence.fixture_state_digest_after:
            return False, "dry_fixture_changed"
        if evidence.fixture_events_count != 0:
            return False, "dry_fixture_events"
        if predicted_steps is None:
            return False, "dry_missing_predicted_steps"
        expected = [
            {"op": step.op, "anchor": step.anchor, "check": step.check}
            for step in proposal.skill.steps
        ]
        if list(predicted_steps) != expected:
            return False, "dry_step_sequence_mismatch"
        return True, "dry_same"
    return False, "unknown_case_kind"


def verdicts_all_pass(evidence: ReplayEvidence) -> bool:
    return bool(evidence.original_task_verdicts) and all(
        item.state == "pass" and bool(item.evidence_ref) for item in evidence.original_task_verdicts
    )


def _report_entry(
    *,
    case_id: str,
    kind: str,
    mutation: str | None,
    executor_raw: Mapping[str, Any] | None,
    evidence: ReplayEvidence,
    duration_ns: int = 0,
    predicted_steps: Sequence[Mapping[str, Any]] | None = None,
    variation_identity: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "case_id": case_id,
        "kind": kind,
        "mutation": mutation,
        "executor": executor_raw,
        "evidence": evidence.to_dict(),
        "duration_ns": duration_ns,
        "predicted_steps": list(predicted_steps) if predicted_steps is not None else None,
        "variation_identity": variation_identity,
    }
    if error is not None:
        entry["error"] = error
    return entry


def _validate_entry(
    entry: Any,
    *,
    kind: str,
    proposal: ProposalDocument,
    expected_case_id: str,
    expected_mutation: str | None,
) -> tuple[bool, str, ReplayEvidence | None]:
    if not isinstance(entry, Mapping):
        return False, "entry_not_object", None
    if set(entry) - _ENTRY_FIELDS:
        return False, "entry_unsupported_fields", None
    if entry.get("case_id") != expected_case_id or entry.get("kind") != kind:
        return False, "entry_case_identity_mismatch", None
    if entry.get("mutation") != expected_mutation:
        return False, "entry_mutation_mismatch", None
    if "error" in entry and entry.get("error") is not None:
        return False, "entry_runtime_error", None
    variation = entry.get("variation_identity")
    if kind in ("positive", "dry"):
        if not isinstance(variation, str) or _HEX64_RE.fullmatch(variation) is None:
            return False, "entry_variation_identity_invalid", None
    elif variation is not None:
        return False, "entry_unexpected_variation_identity", None
    raw_evidence = entry.get("evidence")
    if not isinstance(raw_evidence, (ReplayEvidence, Mapping)):
        return False, "entry_evidence_invalid", None
    try:
        evidence = parse_replay_evidence(raw_evidence)
    except (LearningIntegrityError, LearningValidationError):
        return False, "entry_evidence_invalid", None
    executor_raw = entry.get("executor")
    parsed_executor: dict[str, Any] | None = None
    if kind == "dry":
        if executor_raw is not None:
            return False, "dry_executor_present", evidence
    else:
        try:
            parsed_executor = _parse_executor_result(executor_raw)
        except LearningIntegrityError:
            return False, "entry_executor_invalid", evidence
    predicted = entry.get("predicted_steps")
    if kind == "dry":
        if not isinstance(predicted, list):
            return False, "dry_predicted_missing", evidence
        for item in predicted:
            if not isinstance(item, Mapping) or set(item) != {"op", "anchor", "check"}:
                return False, "dry_predicted_invalid", evidence
    elif predicted is not None:
        return False, "unexpected_predicted_steps", evidence
    duration = entry.get("duration_ns", 0)
    if type(duration) is not int or duration < 0:
        return False, "invalid_duration", evidence
    ok, reason = _case_passes(
        kind=kind,
        proposal=proposal,
        executor_raw=parsed_executor,
        evidence=evidence,
        predicted_steps=cast(list[Mapping[str, Any]] | None, predicted),
        mutation=expected_mutation,
    )
    return ok, reason, evidence


def _proposal_sha(proposal: ProposalDocument) -> str:
    return hashlib.sha256(proposal.canonical_bytes()).hexdigest()


def validate_replay_report(
    proposal: ProposalDocument,
    report: Mapping[str, Any],
) -> ReplayValidation:
    """Recompute readiness from raw stored evidence; never trust stored counters."""
    errors: list[str] = []
    if not isinstance(proposal, ProposalDocument):
        raise LearningValidationError("replay validation requires a ProposalDocument")
    if not isinstance(report, Mapping):
        raise LearningIntegrityError("replay report must be an object")
    allowed = {
        "v",
        "format",
        "proposal_digest",
        "proposal_sha256",
        "scope_hash",
        "generated_utc",
        "positives",
        "negatives",
        "dry",
        "time_saved_per_task_ns",
    }
    if set(report) != allowed:
        raise LearningIntegrityError("replay report has unsupported or missing fields")
    if report.get("v") != 1 or report.get("format") != "deskagent.learning.replay.v1":
        raise LearningIntegrityError("replay report format is invalid")
    if report.get("proposal_digest") != proposal.digest:
        raise LearningIntegrityError("replay report belongs to another digest")
    if report.get("proposal_sha256") != _proposal_sha(proposal):
        raise LearningIntegrityError("replay report belongs to different proposal content")
    if report.get("scope_hash") != proposal.scope_hash:
        raise LearningIntegrityError("replay report scope mismatch")
    saved = report.get("time_saved_per_task_ns")
    if type(saved) is not int:
        raise LearningIntegrityError("replay report time_saved_per_task_ns is invalid")
    generated = report.get("generated_utc")
    if not isinstance(generated, str) or not generated.endswith("Z"):
        raise LearningIntegrityError("replay report timestamp is invalid")

    def _section(name: str) -> list[Any]:
        value = report.get(name)
        if not isinstance(value, list):
            raise LearningIntegrityError(f"replay report {name} must be a list")
        return value

    positives = _section("positives")
    negatives = _section("negatives")
    dry = _section("dry")
    if len(positives) != len(POSITIVE_CASE_IDS):
        errors.append(f"positives_count:{len(positives)}")
    if len(negatives) != len(NEGATIVE_MUTATIONS):
        errors.append(f"negatives_count:{len(negatives)}")
    if len(dry) != len(DRY_CASE_IDS):
        errors.append(f"dry_count:{len(dry)}")
    positives_passed = 0
    negatives_passed = 0
    dry_passed = 0
    seen_refs: set[str] = set()
    seen_variations: set[str] = set()
    for index, expected_id in enumerate(POSITIVE_CASE_IDS):
        if index >= len(positives):
            break
        ok, _reason, entry_evidence = _validate_entry(
            positives[index],
            kind="positive",
            proposal=proposal,
            expected_case_id=expected_id,
            expected_mutation=None,
        )
        variation = positives[index].get("variation_identity")
        ref = entry_evidence.independent_ref if entry_evidence is not None else None
        duplicate_error = False
        if isinstance(ref, str) and ref in seen_refs:
            duplicate_error = True
            errors.append(f"{expected_id}:duplicate_independent_ref")
        elif isinstance(ref, str):
            seen_refs.add(ref)
        if isinstance(variation, str) and variation in seen_variations:
            duplicate_error = True
            errors.append(f"{expected_id}:duplicate_fixture_variation")
        elif isinstance(variation, str):
            seen_variations.add(variation)
        if not ok:
            errors.append(f"{expected_id}:{_reason}")
        elif not duplicate_error:
            positives_passed += 1
    for index, mutation in enumerate(NEGATIVE_MUTATIONS):
        if index >= len(negatives):
            break
        expected_id = f"neg-{mutation}"
        ok, _reason, entry_evidence = _validate_entry(
            negatives[index],
            kind="negative",
            proposal=proposal,
            expected_case_id=expected_id,
            expected_mutation=mutation,
        )
        ref = entry_evidence.independent_ref if entry_evidence is not None else None
        duplicate_error = False
        if isinstance(ref, str) and ref in seen_refs:
            duplicate_error = True
            errors.append(f"{expected_id}:duplicate_independent_ref")
        elif isinstance(ref, str):
            seen_refs.add(ref)
        if not ok:
            errors.append(f"{expected_id}:{_reason}")
        elif not duplicate_error:
            negatives_passed += 1
    for index, expected_id in enumerate(DRY_CASE_IDS):
        if index >= len(dry):
            break
        ok, reason, entry_evidence = _validate_entry(
            dry[index],
            kind="dry",
            proposal=proposal,
            expected_case_id=expected_id,
            expected_mutation=None,
        )
        variation = dry[index].get("variation_identity")
        ref = entry_evidence.independent_ref if entry_evidence is not None else None
        duplicate_error = False
        if isinstance(ref, str) and ref in seen_refs:
            duplicate_error = True
            errors.append(f"{expected_id}:duplicate_independent_ref")
        elif isinstance(ref, str):
            seen_refs.add(ref)
        if isinstance(variation, str) and variation in seen_variations:
            duplicate_error = True
            errors.append(f"{expected_id}:duplicate_fixture_variation")
        elif isinstance(variation, str):
            seen_variations.add(variation)
        if not ok:
            errors.append(f"{expected_id}:{reason}")
        elif not duplicate_error:
            dry_passed += 1
    ok_all = (
        positives_passed == len(POSITIVE_CASE_IDS)
        and negatives_passed == len(NEGATIVE_MUTATIONS)
        and dry_passed == len(DRY_CASE_IDS)
        and not errors
    )
    return ReplayValidation(
        ok=ok_all,
        positives_passed=positives_passed,
        positives_total=len(POSITIVE_CASE_IDS),
        negatives_passed=negatives_passed,
        negatives_total=len(NEGATIVE_MUTATIONS),
        dry_passed=dry_passed,
        dry_total=len(DRY_CASE_IDS),
        errors=tuple(dict.fromkeys(errors)),
    )


def _match_context(runtime: SkillRuntimeContext) -> MatchContext:
    now_raw = runtime.now_utc
    now_value: Any = None
    if callable(now_raw):
        now_value = now_raw()
    elif now_raw is not None:
        now_value = now_raw
    return MatchContext(
        scope=runtime.scope,
        profile_version=runtime.profile_version,
        locale=runtime.locale,
        origin=runtime.origin,
        bundle_id=runtime.bundle_id,
        app_build=runtime.app_build,
        account_scope=runtime.account_scope,
        screen=runtime.screen,
        trusted_facts=dict(runtime.trusted_facts),
        now_utc=now_value,
        grant=runtime.grant,
    )


async def _close_handle(handle: Any) -> None:
    closer = getattr(handle, "close", None)
    if callable(closer):
        result = closer()
        if inspect.isawaitable(result):
            await result


async def _run_positive_case(
    *,
    registry: KnowledgeRegistry,
    proposal: ProposalDocument,
    handle: ReplayCaseHandle,
    expected_case_id: str,
) -> dict[str, Any]:
    if getattr(handle, "case_id", None) != expected_case_id:
        raise LearningIntegrityError("backend positive case id mismatch")
    if getattr(handle, "kind", None) != "positive":
        raise LearningIntegrityError("backend positive kind mismatch")
    scope = handle.scope
    task = handle.task
    runtime = handle.runtime
    if not isinstance(scope, Scope) or not isinstance(task, Task):
        raise LearningIntegrityError("positive fixture handle scope/task invalid")
    if not isinstance(runtime, SkillRuntimeContext):
        raise LearningIntegrityError("positive fixture handle runtime invalid")
    if scope_hash(scope) != proposal.scope_hash or runtime.scope.id != scope.id:
        raise LearningIntegrityError("positive fixture scope binding mismatch")
    if task.scope_id != scope.id:
        raise LearningIntegrityError("positive task scope mismatch")
    executor = SkillExecutor(
        registry,
        runtime=runtime,
        driver=handle.driver,
        contract_registry=handle.contract_registry,
    )
    started = time.monotonic_ns()
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id,
            scope_id=scope.id,
            skill_name=proposal.name,
            digest=proposal.digest,
        ),
    )
    duration_ns = time.monotonic_ns() - started
    raw = _executor_result_dict(result)
    try:
        raw_evidence = await handle.collect_evidence(raw)
        if not isinstance(raw_evidence, (ReplayEvidence, Mapping)):
            raise LearningIntegrityError("positive fixture evidence is malformed")
        evidence = parse_replay_evidence(raw_evidence)
    except Exception as exc:
        raise LearningIntegrityError("positive fixture evidence failed") from exc
    return _report_entry(
        case_id=expected_case_id,
        kind="positive",
        mutation=None,
        executor_raw=raw,
        evidence=evidence,
        duration_ns=duration_ns,
        variation_identity=_fixture_variation_identity(scope, task),
    )


async def _run_negative_case(
    *,
    registry: KnowledgeRegistry,
    proposal: ProposalDocument,
    handle: ReplayCaseHandle,
    mutation: str,
) -> dict[str, Any]:
    expected_case_id = f"neg-{mutation}"
    if getattr(handle, "case_id", None) != expected_case_id:
        raise LearningIntegrityError("backend negative case id mismatch")
    if getattr(handle, "kind", None) != "negative" or getattr(handle, "mutation", None) != mutation:
        raise LearningIntegrityError("backend negative case mutation mismatch")
    scope = handle.scope
    task = handle.task
    runtime = handle.runtime
    if not isinstance(scope, Scope) or not isinstance(task, Task):
        raise LearningIntegrityError("negative fixture handle scope/task invalid")
    if not isinstance(runtime, SkillRuntimeContext):
        raise LearningIntegrityError("negative fixture handle runtime invalid")
    if scope_hash(scope) != proposal.scope_hash or runtime.scope.id != scope.id:
        raise LearningIntegrityError("negative fixture scope binding mismatch")
    if task.scope_id != scope.id:
        raise LearningIntegrityError("negative task scope mismatch")
    executor = SkillExecutor(
        registry,
        runtime=runtime,
        driver=handle.driver,
        contract_registry=handle.contract_registry,
    )
    started = time.monotonic_ns()
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id,
            scope_id=scope.id,
            skill_name=proposal.name,
            digest=proposal.digest,
        ),
    )
    duration_ns = time.monotonic_ns() - started
    raw = _executor_result_dict(result)
    try:
        raw_evidence = await handle.collect_evidence(raw)
        if not isinstance(raw_evidence, (ReplayEvidence, Mapping)):
            raise LearningIntegrityError("negative fixture evidence is malformed")
        evidence = parse_replay_evidence(raw_evidence)
    except Exception as exc:
        raise LearningIntegrityError("negative fixture evidence failed") from exc
    return _report_entry(
        case_id=expected_case_id,
        kind="negative",
        mutation=mutation,
        executor_raw=raw,
        evidence=evidence,
        duration_ns=duration_ns,
    )


async def _run_dry_case(
    *,
    registry: KnowledgeRegistry,
    proposal: ProposalDocument,
    handle: ReplayCaseHandle,
    expected_case_id: str,
) -> dict[str, Any]:
    if getattr(handle, "case_id", None) != expected_case_id:
        raise LearningIntegrityError("backend dry case id mismatch")
    if getattr(handle, "kind", None) != "dry":
        raise LearningIntegrityError("backend dry kind mismatch")
    scope = handle.scope
    task = handle.task
    runtime = handle.runtime
    if not isinstance(scope, Scope) or not isinstance(task, Task):
        raise LearningIntegrityError("dry fixture handle scope/task invalid")
    if not isinstance(runtime, SkillRuntimeContext):
        raise LearningIntegrityError("dry fixture handle runtime invalid")
    if scope_hash(scope) != proposal.scope_hash or runtime.scope.id != scope.id:
        raise LearningIntegrityError("dry fixture scope binding mismatch")
    if task.scope_id != scope.id:
        raise LearningIntegrityError("dry task scope mismatch")
    controller = getattr(handle.driver, "controller", None)
    if controller is not None and hasattr(controller, "now_ns"):
        deadline = int(controller.now_ns()) + 5_000_000_000
    else:
        deadline = 5_000_000_000
    observation = await handle.driver.observe(scope, deadline)
    if not isinstance(observation, Observation):
        raise LearningIntegrityError("dry driver observation is invalid")
    matcher = KnowledgeMatcher(registry, scope=scope, context=_match_context(runtime))
    candidates = matcher.match(task, observation)
    matched = [
        item for item in candidates if item.name == proposal.name and item.digest == proposal.digest
    ]
    if len(matched) != 1:
        raise LearningIntegrityError("dry candidate did not uniquely match fixture")
    bundle = registry.active(scope, proposal.map.app, proposal.name)
    if bundle is None or bundle.digest != proposal.digest:
        raise LearningIntegrityError("dry active replay bundle digest mismatch")
    templates = compile_templates(bundle, task, contract_registry=handle.contract_registry)
    predicted = [
        {"op": item.op.value, "anchor": item.anchor.id, "check": item.check_name}
        for item in templates
    ]
    if templates and templates[-1].final_task_checks != tuple(task.checks):
        raise LearningIntegrityError("dry compile did not retain original task checks")
    started = time.monotonic_ns()
    try:
        raw_evidence = await handle.collect_evidence(None)
        if not isinstance(raw_evidence, (ReplayEvidence, Mapping)):
            raise LearningIntegrityError("dry fixture evidence is malformed")
        evidence = parse_replay_evidence(raw_evidence)
    except Exception as exc:
        raise LearningIntegrityError("dry fixture evidence failed") from exc
    duration_ns = time.monotonic_ns() - started
    return _report_entry(
        case_id=expected_case_id,
        kind="dry",
        mutation=None,
        executor_raw=None,
        evidence=evidence,
        duration_ns=duration_ns,
        predicted_steps=predicted,
        variation_identity=_fixture_variation_identity(scope, task),
    )


async def replay_proposal(
    proposal: ProposalDocument,
    *,
    scope: Scope,
    store: LearningStore,
    backend: ReplayBackend,
    now_utc: datetime | None = None,
) -> ReplayRunResult:
    """Run real 10/5/5 replay on disposable fixtures and update READY state."""
    if not isinstance(proposal, ProposalDocument):
        raise LearningValidationError("replay requires a ProposalDocument")
    if not isinstance(store, LearningStore):
        raise LearningValidationError("replay requires a private LearningStore")
    if not isinstance(scope, Scope) or scope_hash(scope) != proposal.scope_hash:
        raise LearningValidationError("replay scope binding differs from proposal scope")
    started = time.monotonic_ns()
    check_time = now_utc or datetime.now(UTC)
    verify_proposal_sources(store, proposal, now_utc=check_time)
    summary = store.proposal_summary(proposal.digest)
    if summary.status not in ("DRAFT", "READY", "FAILED"):
        raise LearningBlockedError("only DRAFT/READY/FAILED proposals can be replayed")
    lint = lint_proposal(proposal, scope=scope, now_utc=now_utc)
    if not lint.ok:
        store.record_cost(
            "validation", scope_hash=proposal.scope_hash, duration_ns=0, ref=proposal.digest
        )
        raise LearningBlockedError("proposal lint failed; replay is not allowed")
    work_dir = Path(
        tempfile.mkdtemp(prefix=f".replay-{proposal.digest[:12]}-", dir=str(store.root))
    )
    os.chmod(work_dir, 0o700)
    positives: list[dict[str, Any]] = []
    negatives: list[dict[str, Any]] = []
    dry: list[dict[str, Any]] = []
    seen_variations: set[str] = set()
    seen_refs: set[str] = set()

    def _check_uniqueness(entry: dict[str, Any], kind: str, mutation: str | None) -> dict[str, Any]:
        if "error" in entry:
            return entry
        variation = entry.get("variation_identity")
        raw_evidence = entry.get("evidence")
        ref = raw_evidence.get("independent_ref") if isinstance(raw_evidence, Mapping) else None
        duplicate = False
        if isinstance(ref, str):
            if ref in seen_refs:
                duplicate = True
            else:
                seen_refs.add(ref)
        if kind in ("positive", "dry") and isinstance(variation, str):
            if variation in seen_variations:
                duplicate = True
            else:
                seen_variations.add(variation)
        if duplicate:
            return _error_entry(
                str(entry.get("case_id")),
                kind,
                mutation,
                LearningValidationError("duplicate fixture variation or independent ref"),
            )
        return entry

    try:
        for index, expected_id in enumerate(POSITIVE_CASE_IDS):
            handle: Any = None
            registry: KnowledgeRegistry | None = None
            try:
                registry = _fresh_replay_registry(
                    work_dir, f"pos-{index:02d}", proposal, scope, now_utc
                )
                handle = await backend.open_positive(index, proposal)
                entry = await _run_positive_case(
                    registry=registry,
                    proposal=proposal,
                    handle=handle,
                    expected_case_id=expected_id,
                )
            except Exception as exc:
                entry = _error_entry(expected_id, "positive", None, exc)
            finally:
                if handle is not None:
                    await _close_handle(handle)
                if registry is not None:
                    with contextlib.suppress(Exception):
                        registry.close()
            positives.append(_check_uniqueness(entry, "positive", None))
        for index, mutation in enumerate(NEGATIVE_MUTATIONS):
            expected_id = f"neg-{mutation}"
            handle = None
            registry = None
            try:
                registry = _fresh_replay_registry(
                    work_dir, f"neg-{index:02d}", proposal, scope, now_utc
                )
                handle = await backend.open_negative(mutation, proposal)
                entry = await _run_negative_case(
                    registry=registry,
                    proposal=proposal,
                    handle=handle,
                    mutation=mutation,
                )
            except Exception as exc:
                entry = _error_entry(expected_id, "negative", mutation, exc)
            finally:
                if handle is not None:
                    await _close_handle(handle)
                if registry is not None:
                    with contextlib.suppress(Exception):
                        registry.close()
            negatives.append(_check_uniqueness(entry, "negative", mutation))
        for index, expected_id in enumerate(DRY_CASE_IDS):
            handle = None
            registry = None
            try:
                registry = _fresh_replay_registry(
                    work_dir, f"dry-{index:02d}", proposal, scope, now_utc
                )
                handle = await backend.open_dry(index, proposal)
                entry = await _run_dry_case(
                    registry=registry,
                    proposal=proposal,
                    handle=handle,
                    expected_case_id=expected_id,
                )
            except Exception as exc:
                entry = _error_entry(expected_id, "dry", None, exc)
            finally:
                if handle is not None:
                    await _close_handle(handle)
                if registry is not None:
                    with contextlib.suppress(Exception):
                        registry.close()
            dry.append(_check_uniqueness(entry, "dry", None))
    finally:
        with contextlib.suppress(Exception):
            import shutil

            shutil.rmtree(work_dir)
    elapsed = time.monotonic_ns() - started
    now = now_utc or datetime.now(UTC)
    capture_costs = store.cost_summary(
        proposal.scope_hash, refs=list(proposal.provenance.trace_ids)
    )["capture"]
    positive_durations = [
        int(entry.get("duration_ns", 0)) for entry in positives if isinstance(entry, Mapping)
    ]
    replay_avg = sum(positive_durations) // len(positive_durations) if positive_durations else 0
    capture_count = capture_costs.get("count", 0)
    capture_avg = capture_costs.get("duration_ns", 0) // capture_count if capture_count > 0 else 0
    time_saved = capture_avg - replay_avg
    report: dict[str, Any] = {
        "v": 1,
        "format": "deskagent.learning.replay.v1",
        "proposal_digest": proposal.digest,
        "proposal_sha256": _proposal_sha(proposal),
        "scope_hash": proposal.scope_hash,
        "generated_utc": format_rfc3339_utc(now),
        "positives": positives,
        "negatives": negatives,
        "dry": dry,
        "time_saved_per_task_ns": time_saved,
    }
    from .promote import _promotion_lock

    with _promotion_lock(store.root):
        try:
            verify_proposal_sources(store, proposal, now_utc=now)
            current_summary = store.proposal_summary(proposal.digest)
            if current_summary.status not in ("DRAFT", "READY", "FAILED"):
                raise LearningBlockedError("proposal was invalidated during replay")
        except LearningError:
            store.record_cost(
                "validation",
                scope_hash=proposal.scope_hash,
                duration_ns=elapsed,
                ref=proposal.digest,
                now_utc=now,
            )
            raise
        report_sha = store.save_replay_report(proposal.digest, report)
        validation = validate_replay_report(proposal, report)
        review_digest = compute_review_digest(proposal, replay_report_sha256=report_sha)
        status = "READY" if validation.ok else "FAILED"
        store.save_proposal(
            proposal.digest,
            proposal.model_dump(mode="json"),
            scope_hash=proposal.scope_hash,
            app=proposal.app,
            name=proposal.name,
            version=proposal.version,
            status=status,
            bundle_digest=proposal.digest,
            review_digest=review_digest,
        )
        store.record_cost(
            "validation",
            scope_hash=proposal.scope_hash,
            duration_ns=elapsed,
            ref=proposal.digest,
            now_utc=now,
        )
        validation = validate_replay_report(proposal, report)
    return ReplayRunResult(
        ok=validation.ok,
        status=status,
        review_digest=review_digest,
        report_sha256=report_sha,
        validation=validation,
        report=report,
    )


def _fresh_replay_registry(
    work_dir: Path,
    label: str,
    proposal: ProposalDocument,
    scope: Scope,
    now_utc: datetime | None,
) -> KnowledgeRegistry:
    """Install/activate the DRAFT only in an isolated throwaway registry."""
    registry = KnowledgeRegistry(work_dir / label, clock=lambda: now_utc or datetime.now(UTC))
    try:
        installed = registry.install_bundle(
            proposal.map,
            proposal.rules,
            proposal.skill,
            scope=scope,
            operator=local_operator(),
            review_ref=f"learning-replay:{proposal.digest[:32]}",
        )
        if installed.digest != proposal.digest:
            raise LearningIntegrityError("replay bundle digest differs from proposal digest")
        registry.activate(installed.digest, scope=scope, operator=local_operator())
    except BaseException:
        with contextlib.suppress(Exception):
            registry.close()
        raise
    return registry


def _error_entry(
    case_id: str,
    kind: str,
    mutation: str | None,
    exc: BaseException,
) -> dict[str, Any]:
    reason = type(exc).__name__
    return {
        "case_id": case_id,
        "kind": kind,
        "mutation": mutation,
        "executor": None,
        "evidence": None,
        "duration_ns": 0,
        "predicted_steps": None,
        "variation_identity": None,
        "error": reason[:64],
    }


def break_even_repetitions(*, onboarding_cost: int, per_task_savings: int) -> int | None:
    """Ceiling of onboarding cost divided by positive per-task savings."""
    if type(onboarding_cost) is not int or onboarding_cost < 0:
        raise LearningValidationError("onboarding_cost must be a non-negative integer")
    if type(per_task_savings) is not int:
        raise LearningValidationError("per_task_savings must be an integer")
    if onboarding_cost == 0:
        return 0 if per_task_savings > 0 else None
    if per_task_savings <= 0:
        return None
    return (onboarding_cost + per_task_savings - 1) // per_task_savings
