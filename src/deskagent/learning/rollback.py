"""Disable, drift/withdrawal enforcement, revocation and fail-closed rollback.

Learned bundles are disabled on drift, withdrawal, source deletion and failed
verification; the state is persisted in the private learning store so restart
keeps them disabled.  Rollback only enables a previously reviewed compatible
digest with explicit typed operator approval; otherwise the skill stays
disabled and purge never silently re-enables an older version.
"""

from __future__ import annotations

import contextlib
import hashlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..contracts.types import Scope
from ..knowledge.registry import (
    KnowledgeOperator,
    KnowledgeRegistry,
    LoadedBundle,
    RuntimeGuard,
    active_pointer_digest,
    scope_hash,
)
from ..knowledge.schema import canonical_json_bytes
from ..knowledge.validate import (
    KnowledgeDisabledError,
    KnowledgeError,
    KnowledgeNotFoundError,
    KnowledgeQuarantinedError,
)
from .capture import (
    AffectedBundle,
    LearningBlockedError,
    LearningConflictError,
    LearningError,
    LearningIntegrityError,
    LearningNotFoundError,
    LearningPermissionError,
    LearningStore,
    LearningValidationError,
)
from .promote import _promotion_lock

__all__ = [
    "DisableResult",
    "RestartAction",
    "RevocationNotice",
    "RollbackApproval",
    "RollbackOutcome",
    "RollbackReview",
    "build_rollback_review",
    "disable_affected_bundles",
    "disable_learned_skill",
    "enforce_on_restart",
    "mint_rollback_approval",
    "notify_failed_verification",
    "profile_quarantine_on_drift",
    "reconcile_revocation",
    "revoke_active_digest",
    "rollback_learned_skill",
]

_ROLLBACK_MINT = object()
_APPROVAL_CHANNELS = frozenset(
    {
        "linux-foreground-tty",
        "mac-native-host",
        "trusted-operator-channel",
        "test-fake-operator",
    }
)
_SAFE_TOKEN_RE = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def _safe_reason(reason: str) -> str:
    if (
        not isinstance(reason, str)
        or not reason.strip()
        or _SAFE_TOKEN_RE.fullmatch(reason) is None
    ):
        raise LearningValidationError("reason must be a safe short token")
    return reason


def _capability_for(
    registry: KnowledgeRegistry,
    scope: Scope,
    *,
    operator: KnowledgeOperator | None,
    runtime_guard: RuntimeGuard | None,
) -> KnowledgeOperator | RuntimeGuard:
    if runtime_guard is not None:
        if not isinstance(runtime_guard, RuntimeGuard):
            raise LearningPermissionError("runtime guard must be a scope-bound RuntimeGuard")
        if runtime_guard.scope_hash != scope_hash(scope):
            raise LearningPermissionError("runtime guard belongs to another scope")
        return runtime_guard
    if operator is not None:
        if not isinstance(operator, KnowledgeOperator):
            raise LearningPermissionError("disable requires a local KnowledgeOperator")
        return operator
    return registry.new_runtime_guard(scope)


@dataclass(frozen=True)
class DisableResult:
    name: str
    scope_hash: str
    digest: str | None
    status: str
    reason: str


@dataclass(frozen=True)
class RevocationNotice:
    revocation_id: int
    digest: str
    name: str
    scope_hash: str
    reason: str
    reconciled: bool = False


@dataclass(frozen=True)
class RestartAction:
    name: str
    digest: str
    previous_status: str
    new_status: str
    reason: str


@dataclass(frozen=True)
class RollbackReview:
    scope_hash: str
    app: str
    name: str
    current_digest: str | None
    candidates: tuple[Mapping[str, Any], ...]
    selected_digest: str | None
    reason: str | None
    review_digest: str
    display_text: str


@dataclass(frozen=True)
class RollbackOutcome:
    enabled: bool
    name: str
    scope_hash: str
    active_digest: str | None
    target_digest: str | None
    reason: str
    review_digest: str


class RollbackApproval:
    """Typed operator approval bound to rollback review/scope/name/target."""

    __slots__ = (
        "_app",
        "_approval_id",
        "_channel",
        "_current_digest",
        "_name",
        "_review_digest",
        "_scope_hash",
        "_target_digest",
        "_token",
    )
    _scope_hash: str
    _app: str
    _name: str
    _current_digest: str | None
    _target_digest: str | None
    _review_digest: str
    _channel: str
    _approval_id: str

    def __init__(
        self,
        *,
        _mint: object | None = None,
        scope_hash_value: str = "",
        app: str = "",
        name: str = "",
        current_digest: str | None = None,
        target_digest: str | None = None,
        review_digest: str = "",
        channel: str = "",
        approval_id: str = "",
    ) -> None:
        if _mint is not _ROLLBACK_MINT:
            raise LearningPermissionError(
                "rollback approval must be issued by a trusted operator channel"
            )
        if not isinstance(scope_hash_value, str) or len(scope_hash_value) != 64:
            raise LearningPermissionError("rollback approval scope hash is invalid")
        if not isinstance(app, str) or not app or not isinstance(name, str) or "." not in name:
            raise LearningPermissionError("rollback approval skill identity is invalid")
        if not isinstance(review_digest, str) or len(review_digest) != 64:
            raise LearningPermissionError("rollback approval review digest is invalid")
        if channel not in _APPROVAL_CHANNELS:
            raise LearningPermissionError("rollback approval channel is not trusted")
        object.__setattr__(self, "_token", uuid.uuid4().hex)
        object.__setattr__(self, "_scope_hash", scope_hash_value)
        object.__setattr__(self, "_app", app)
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_current_digest", current_digest)
        object.__setattr__(self, "_target_digest", target_digest)
        object.__setattr__(self, "_review_digest", review_digest)
        object.__setattr__(self, "_channel", channel)
        object.__setattr__(self, "_approval_id", approval_id or uuid.uuid4().hex)

    @property
    def scope_hash(self) -> str:
        return str(object.__getattribute__(self, "_scope_hash"))

    @property
    def app(self) -> str:
        return str(object.__getattribute__(self, "_app"))

    @property
    def name(self) -> str:
        return str(object.__getattribute__(self, "_name"))

    @property
    def current_digest(self) -> str | None:
        value = object.__getattribute__(self, "_current_digest")
        return str(value) if value is not None else None

    @property
    def target_digest(self) -> str | None:
        value = object.__getattribute__(self, "_target_digest")
        return str(value) if value is not None else None

    @property
    def review_digest(self) -> str:
        return str(object.__getattribute__(self, "_review_digest"))

    @property
    def channel(self) -> str:
        return str(object.__getattribute__(self, "_channel"))

    def __setattr__(self, name: str, value: Any) -> None:
        del name, value
        raise TypeError("RollbackApproval is immutable")

    def __reduce__(self) -> Any:
        raise TypeError("RollbackApproval cannot be serialized")


def mint_rollback_approval(review: RollbackReview, *, channel: str) -> RollbackApproval:
    if not isinstance(review, RollbackReview):
        raise LearningPermissionError("rollback approval requires a validated review")
    return RollbackApproval(
        _mint=_ROLLBACK_MINT,
        scope_hash_value=review.scope_hash,
        app=review.app,
        name=review.name,
        current_digest=review.current_digest,
        target_digest=review.selected_digest,
        review_digest=review.review_digest,
        channel=channel,
    )


def _split_name(name: str) -> tuple[str, str]:
    if not isinstance(name, str) or "." not in name:
        raise LearningValidationError("skill name must be app-qualified")
    app, _, skill = name.partition(".")
    if not app or not skill:
        raise LearningValidationError("skill name must be app-qualified")
    return app, name


def _fingerprint_compatible(first: Any, second: Any) -> bool:
    return bool(
        first.profile_version == second.profile_version
        and first.origin == second.origin
        and first.bundle_id == second.bundle_id
        and first.account_scope == second.account_scope
        and first.locale == second.locale
    )


def _registry_status(registry: KnowledgeRegistry, digest: str, scope: Scope) -> str | None:
    try:
        return registry.status(digest, scope).value
    except KnowledgeError:
        return None


def _disable_registry_digest(
    registry: KnowledgeRegistry,
    scope: Scope,
    digest: str,
    *,
    reason: str,
    capability: KnowledgeOperator | RuntimeGuard,
) -> None:
    try:
        registry.disable(
            digest,
            scope=scope,
            reason=_safe_reason(reason),
            capability=capability,
        )
    except (KnowledgeNotFoundError, KnowledgeError) as exc:
        raise LearningBlockedError("registry refused to disable learned digest") from exc


def disable_learned_skill(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    name: str,
    *,
    reason: str = "operator_disabled",
    operator: KnowledgeOperator | None = None,
    runtime_guard: RuntimeGuard | None = None,
) -> DisableResult:
    if not isinstance(store, LearningStore):
        raise LearningValidationError("disable requires a LearningStore")
    if not isinstance(registry, KnowledgeRegistry):
        raise LearningValidationError("disable requires a KnowledgeRegistry")
    if not isinstance(scope, Scope):
        raise LearningValidationError("disable requires a validated Scope")
    app, full_name = _split_name(name)
    safe_reason = _safe_reason(reason)
    capability = _capability_for(registry, scope, operator=operator, runtime_guard=runtime_guard)
    scope_value = scope_hash(scope)
    rows = store.learned_bundles(scope_hash=scope_value, app=app, name=full_name)
    if not rows:
        raise LearningNotFoundError("no learned skill is registered for this scope and name")
    active = active_pointer_digest(registry, scope, app, full_name)
    target_digest = active
    if target_digest is None:
        for row in reversed(rows):
            if row["status"] in ("ACTIVE", "DISABLED_PENDING_REVIEW", "REVOKED"):
                target_digest = str(row["digest"])
                break
    if target_digest is not None:
        status = _registry_status(registry, target_digest, scope)
        if status not in ("DISABLED", "QUARANTINED"):
            _disable_registry_digest(
                registry,
                scope,
                target_digest,
                reason=safe_reason,
                capability=capability,
            )
        for row in rows:
            if str(row["digest"]) == target_digest:
                store.set_learned_bundle_status(
                    scope_hash=scope_value,
                    app=app,
                    name=full_name,
                    digest=target_digest,
                    status="DISABLED_PENDING_REVIEW",
                    reason=safe_reason,
                )
        with contextlib.suppress(Exception):
            for summary in store.list_proposals(scope_hash=scope_value):
                if (
                    summary.app == app
                    and summary.name == full_name
                    and summary.digest == target_digest
                ):
                    store.set_proposal_status(target_digest, "DISABLED")
    else:
        for row in rows:
            store.set_learned_bundle_status(
                scope_hash=scope_value,
                app=app,
                name=full_name,
                digest=str(row["digest"]),
                status="DISABLED_PENDING_REVIEW",
                reason=safe_reason,
            )
    return DisableResult(
        name=full_name,
        scope_hash=scope_value,
        digest=target_digest,
        status="DISABLED_PENDING_REVIEW",
        reason=safe_reason,
    )


def disable_affected_bundles(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    affected: list[AffectedBundle] | tuple[AffectedBundle, ...],
    *,
    operator: KnowledgeOperator | None = None,
    reason: str = "source_changed_pending_review",
) -> list[DisableResult]:
    results: list[DisableResult] = []
    safe_reason = _safe_reason(reason)
    if not affected:
        return results
    scope_value = scope_hash(scope)
    capability: KnowledgeOperator | RuntimeGuard
    if operator is not None:
        if not isinstance(operator, KnowledgeOperator):
            raise LearningPermissionError("disable requires a local KnowledgeOperator")
        capability = operator
    else:
        capability = registry.new_runtime_guard(scope)
    for item in affected:
        if item.scope_hash != scope_value:
            continue
        try:
            status = _registry_status(registry, item.digest, scope)
            if status not in ("DISABLED", "QUARANTINED"):
                _disable_registry_digest(
                    registry,
                    scope,
                    item.digest,
                    reason=safe_reason,
                    capability=capability,
                )
            if active_pointer_digest(registry, scope, item.app, item.name) == item.digest:
                store.set_learned_bundle_status(
                    scope_hash=scope_value,
                    app=item.app,
                    name=item.name,
                    digest=item.digest,
                    status="DISABLED_PENDING_REVIEW",
                    reason=safe_reason,
                )
            results.append(
                DisableResult(
                    name=item.name,
                    scope_hash=scope_value,
                    digest=item.digest,
                    status="DISABLED_PENDING_REVIEW",
                    reason=safe_reason,
                )
            )
        except LearningError:
            continue
    return results


def profile_quarantine_on_drift(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    name: str,
    *,
    reason: str = "drift_pending_review",
    operator: KnowledgeOperator | None = None,
    runtime_guard: RuntimeGuard | None = None,
) -> DisableResult:
    """Quarantine the active learned digest before any further dispatch."""
    if not isinstance(store, LearningStore) or not isinstance(registry, KnowledgeRegistry):
        raise LearningValidationError("drift quarantine requires store and registry")
    if not isinstance(scope, Scope):
        raise LearningValidationError("drift quarantine requires a validated Scope")
    app, full_name = _split_name(name)
    safe_reason = _safe_reason(reason)
    capability = _capability_for(registry, scope, operator=operator, runtime_guard=runtime_guard)
    scope_value = scope_hash(scope)
    active = active_pointer_digest(registry, scope, app, full_name)
    if active is None:
        raise LearningNotFoundError("no active learned skill to quarantine")
    rows = store.learned_bundles(scope_hash=scope_value, app=app, name=full_name)
    if not any(str(row["digest"]) == active for row in rows):
        raise LearningNotFoundError("active digest is not a learned bundle in this scope")
    try:
        registry.quarantine(active, scope=scope, reason=safe_reason, capability=capability)
    except (KnowledgeNotFoundError, KnowledgeError) as exc:
        raise LearningBlockedError("registry refused to quarantine drifted digest") from exc
    store.set_learned_bundle_status(
        scope_hash=scope_value,
        app=app,
        name=full_name,
        digest=active,
        status="DISABLED_PENDING_REVIEW",
        reason=safe_reason,
    )
    return DisableResult(
        name=full_name,
        scope_hash=scope_value,
        digest=active,
        status="DISABLED_PENDING_REVIEW",
        reason=safe_reason,
    )


def revoke_active_digest(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    name: str,
    *,
    reason: str,
    digest: str | None = None,
    runtime_guard: RuntimeGuard | None = None,
    operator: KnowledgeOperator | None = None,
) -> RevocationNotice:
    if not isinstance(store, LearningStore) or not isinstance(registry, KnowledgeRegistry):
        raise LearningValidationError("revocation requires store and registry")
    if not isinstance(scope, Scope):
        raise LearningValidationError("revocation requires a validated Scope")
    app, full_name = _split_name(name)
    safe_reason = _safe_reason(reason)
    scope_value = scope_hash(scope)
    active = active_pointer_digest(registry, scope, app, full_name)
    target = digest or active
    if target is None:
        raise LearningNotFoundError("no active learned digest is available to revoke")
    rows = store.learned_bundles(scope_hash=scope_value, app=app, name=full_name)
    if not any(str(row["digest"]) == target for row in rows):
        raise LearningNotFoundError("revoked digest is not a learned bundle in this scope")
    capability = _capability_for(registry, scope, operator=operator, runtime_guard=runtime_guard)
    status = _registry_status(registry, target, scope)
    if status not in ("DISABLED", "QUARANTINED"):
        _disable_registry_digest(registry, scope, target, reason=safe_reason, capability=capability)
    store.set_learned_bundle_status(
        scope_hash=scope_value,
        app=app,
        name=full_name,
        digest=target,
        status="REVOKED",
        reason=safe_reason,
    )
    with contextlib.suppress(Exception):
        for summary in store.list_proposals(scope_hash=scope_value):
            if summary.app == app and summary.name == full_name and summary.digest == target:
                store.set_proposal_status(target, "DISABLED")
    revocation_id = store.record_revocation(
        scope_hash=scope_value,
        app=app,
        name=full_name,
        digest=target,
        reason=safe_reason,
    )
    return RevocationNotice(
        revocation_id=revocation_id,
        digest=target,
        name=full_name,
        scope_hash=scope_value,
        reason=safe_reason,
    )


def notify_failed_verification(
    result: Any,
    *,
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    name: str | None = None,
) -> RevocationNotice | None:
    """Revoke the active learned digest when verification fails/quarantines."""
    status = str(getattr(getattr(result, "status", None), "value", getattr(result, "status", "")))
    diagnostic = getattr(result, "diagnostic", None)
    reason = str(getattr(diagnostic, "reason", "") or "")
    if status not in (
        "quarantined",
        "reconciliation_required",
        "refused",
        "blocked",
        "timeout",
    ) and reason not in ("unexpected_postcondition", "verification_failed", "postcondition_failed"):
        return None
    skill_name = name or getattr(result, "skill_name", None)
    if not isinstance(skill_name, str) or "." not in skill_name:
        return None
    active = active_pointer_digest(registry, scope, skill_name.split(".", 1)[0], skill_name)
    if active is None:
        return None
    rows = store.learned_bundles(scope_hash=scope_hash(scope), name=skill_name)
    if not any(str(row["digest"]) == active for row in rows):
        return None
    safe_reason = "failed_verification" if not reason else _safe_reason(reason)
    return revoke_active_digest(
        store,
        registry,
        scope,
        skill_name,
        reason=safe_reason,
        digest=active,
        runtime_guard=registry.new_runtime_guard(scope),
    )


def reconcile_revocation(
    store: LearningStore,
    revocation_id: int,
    *,
    operator: KnowledgeOperator,
    reconciled_by: str = "operator",
    scope: Scope | None = None,
    expected_digest: str | None = None,
) -> None:
    if not isinstance(operator, KnowledgeOperator):
        raise LearningPermissionError("reconciliation requires a local KnowledgeOperator")
    if not isinstance(store, LearningStore):
        raise LearningValidationError("reconciliation requires a LearningStore")
    scope_value: str | None = None
    if scope is not None:
        if not isinstance(scope, Scope):
            raise LearningValidationError("reconciliation requires a validated scope")
        scope_value = scope_hash(scope)
    store.reconcile_revocation(
        revocation_id,
        reconciled_by=reconciled_by,
        scope_value=scope_value,
        expected_digest=expected_digest,
    )


def enforce_on_restart(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
) -> list[RestartAction]:
    """Re-apply persisted disable/revocation/tombstone state after restart."""
    if not isinstance(store, LearningStore) or not isinstance(registry, KnowledgeRegistry):
        raise LearningValidationError("restart enforcement requires store and registry")
    if not isinstance(scope, Scope):
        raise LearningValidationError("restart enforcement requires a validated Scope")
    scope_value = scope_hash(scope)
    with _promotion_lock(store.root):
        store.purge_expired()
        guard = registry.new_runtime_guard(scope)
        actions: list[RestartAction] = []
        handled: set[str] = set()
        # Tampered active bundles are disabled by ticket 10's verified loader.
        active_bundles: list[LoadedBundle] = []
        with contextlib.suppress(Exception):
            active_bundles = registry.active_bundles(scope)
        for bundle in active_bundles:
            if not bundle.review_ref.startswith("learning:"):
                continue
            rows = store.learned_bundles(scope_hash=scope_value, app=bundle.app, name=bundle.name)
            row = next((item for item in rows if str(item["digest"]) == bundle.digest), None)
            complete = False
            summary = None
            with contextlib.suppress(Exception):
                summary = store.proposal_summary(bundle.digest)
            if row is not None and str(row["status"]) != "ACTIVE":
                # Persisted disable/revocation state is handled below.
                continue
            if (
                row is not None
                and str(row["status"]) == "ACTIVE"
                and summary is not None
                and summary.status == "PUBLISHED"
                and bundle.review_ref == f"learning:{summary.review_digest[:32]}"
            ):
                complete = True
            if complete:
                continue
            with contextlib.suppress(KnowledgeError):
                registry.disable(
                    bundle.digest,
                    scope=scope,
                    reason="incomplete_learned_registration",
                    capability=guard,
                )
            if row is not None:
                store.set_learned_bundle_status(
                    scope_hash=scope_value,
                    app=bundle.app,
                    name=bundle.name,
                    digest=bundle.digest,
                    status="DISABLED_PENDING_REVIEW",
                    reason="incomplete_learned_registration",
                )
            else:
                with contextlib.suppress(LearningError):
                    store.add_learned_bundle(
                        name=bundle.name,
                        app=bundle.app,
                        scope_hash=scope_value,
                        digest=bundle.digest,
                        proposal_digest=bundle.digest,
                        review_digest=(summary.review_digest if summary is not None else "0" * 64),
                        review_ref=bundle.review_ref,
                        trace_ids=(),
                        source_task_ids=(),
                        status="DISABLED_PENDING_REVIEW",
                    )
            actions.append(
                RestartAction(
                    name=bundle.name,
                    digest=bundle.digest,
                    previous_status="ACTIVE",
                    new_status="DISABLED_PENDING_REVIEW",
                    reason="incomplete_learned_registration",
                )
            )
            handled.add(bundle.digest)
        for row in store.learned_bundles(scope_hash=scope_value):
            name = str(row["name"])
            app = str(row["app"])
            digest = str(row["digest"])
            status = str(row["status"])
            reason: str | None = None
            new_status = status
            if digest in handled:
                continue
            if any(store.deleted_source(source) for source in row["source_task_ids"]):
                reason = "source_deleted_pending_review"
                new_status = "DISABLED_PENDING_REVIEW"
            elif status in ("DISABLED_PENDING_REVIEW", "REVOKED"):
                reason = (
                    "persisted_disable_pending_review"
                    if status == "DISABLED_PENDING_REVIEW"
                    else "persisted_revocation"
                )
            elif status == "ACTIVE":
                current = active_pointer_digest(registry, scope, app, name)
                if current != digest:
                    reason = "active_pointer_missing_learned_bundle"
                    new_status = "DISABLED_PENDING_REVIEW"
            if reason is None:
                continue
            registry_status = _registry_status(registry, digest, scope)
            if registry_status not in ("DISABLED", "QUARANTINED"):
                with contextlib.suppress(KnowledgeError):
                    registry.disable(digest, scope=scope, reason=reason, capability=guard)
            if new_status != status:
                store.set_learned_bundle_status(
                    scope_hash=scope_value,
                    app=app,
                    name=name,
                    digest=digest,
                    status=new_status,
                    reason=reason,
                )
            actions.append(
                RestartAction(
                    name=name,
                    digest=digest,
                    previous_status=status,
                    new_status=new_status,
                    reason=reason,
                )
            )
        return actions


def build_rollback_review(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    name: str,
    *,
    to_digest: str | None = None,
) -> RollbackReview:
    if not isinstance(store, LearningStore) or not isinstance(registry, KnowledgeRegistry):
        raise LearningValidationError("rollback review requires store and registry")
    if not isinstance(scope, Scope):
        raise LearningValidationError("rollback review requires a validated Scope")
    app, full_name = _split_name(name)
    scope_value = scope_hash(scope)
    current = active_pointer_digest(registry, scope, app, full_name)
    rows = store.learned_bundles(scope_hash=scope_value, app=app, name=full_name)
    if not rows:
        raise LearningNotFoundError("no learned skill is registered for rollback")
    pending = store.pending_revocations(scope_hash=scope_value, app=app, name=full_name)
    current_fp = None
    if current is not None:
        try:
            current_bundle = registry.load(current, scope)
            current_fp = current_bundle.map.fingerprint
        except KnowledgeError:
            current_fp = None
    candidates: list[dict[str, Any]] = []
    selected: str | None = None
    reason: str | None = None
    if pending:
        reason = "reconciliation_required"
    ordered = sorted(rows, key=lambda item: str(item["created_utc"]), reverse=True)
    for row in ordered:
        digest = str(row["digest"])
        if digest == current:
            continue
        if str(row["status"]) not in ("SUPERSEDED", "ROLLED_BACK"):
            continue
        try:
            bundle: LoadedBundle = registry.load(digest, scope)
        except (KnowledgeDisabledError, KnowledgeQuarantinedError, KnowledgeError):
            continue
        if bundle.name != full_name or bundle.app != app:
            continue
        compatible = current_fp is None or _fingerprint_compatible(
            current_fp, bundle.map.fingerprint
        )
        candidates.append(
            {
                "digest": digest,
                "version": bundle.version,
                "compatible": compatible,
                "review_ref": bundle.review_ref,
            }
        )
        if compatible and selected is None:
            selected = digest
    if to_digest is not None:
        if any(item["digest"] == to_digest and item["compatible"] for item in candidates):
            selected = to_digest
        else:
            selected = None
            reason = "target_not_previously_reviewed_compatible"
    if selected is None and reason is None:
        reason = "no_previously_reviewed_compatible_digest"
    if pending and to_digest is None:
        selected = None
        reason = "reconciliation_required"
    payload = {
        "v": 1,
        "scope_hash": scope_value,
        "app": app,
        "name": full_name,
        "current_digest": current,
        "candidates": candidates,
        "selected_digest": selected,
        "reason": reason,
    }
    review_digest = hashlib.sha256(
        b"deskagent.learning.rollback-review.v1\x00" + canonical_json_bytes(payload)
    ).hexdigest()
    display = (
        f"Rollback learned skill {full_name}?\n"
        f"Scope: {scope_value}\n"
        f"Current: {current or '-'}\n"
        f"Target: {selected or '-'}\n"
        f"Reason: {reason or 'compatible reviewed target'}"
    )
    return RollbackReview(
        scope_hash=scope_value,
        app=app,
        name=full_name,
        current_digest=current,
        candidates=tuple(candidates),
        selected_digest=selected,
        reason=reason,
        review_digest=review_digest,
        display_text=display,
    )


def _ensure_current_disabled(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    app: str,
    name: str,
    *,
    operator: KnowledgeOperator,
    reason: str,
) -> None:
    scope_value = scope_hash(scope)
    active = active_pointer_digest(registry, scope, app, name)
    if active is not None:
        status = _registry_status(registry, active, scope)
        if status not in ("DISABLED", "QUARANTINED"):
            with contextlib.suppress(LearningError):
                registry.disable(active, scope=scope, reason=reason, capability=operator)
        for row in store.learned_bundles(scope_hash=scope_value, app=app, name=name):
            if str(row["digest"]) == active:
                store.set_learned_bundle_status(
                    scope_hash=scope_value,
                    app=app,
                    name=name,
                    digest=active,
                    status="DISABLED_PENDING_REVIEW",
                    reason=reason,
                )


def rollback_learned_skill(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    name: str,
    *,
    approval: RollbackApproval,
    operator: KnowledgeOperator,
    to_digest: str | None = None,
    now_utc: datetime | None = None,
) -> RollbackOutcome:
    """Enable only an explicitly approved previously reviewed compatible digest."""
    del now_utc
    if not isinstance(store, LearningStore) or not isinstance(registry, KnowledgeRegistry):
        raise LearningValidationError("rollback requires store and registry")
    if not isinstance(scope, Scope):
        raise LearningValidationError("rollback requires a validated Scope")
    if not isinstance(operator, KnowledgeOperator):
        raise LearningPermissionError("rollback requires a local KnowledgeOperator")
    if not isinstance(approval, RollbackApproval):
        raise LearningPermissionError("rollback requires a typed RollbackApproval")
    app, full_name = _split_name(name)
    scope_value = scope_hash(scope)
    if approval.scope_hash != scope_value or approval.name != full_name or approval.app != app:
        raise LearningPermissionError("rollback approval is bound to a different scope or skill")
    with _promotion_lock(store.root):
        review = build_rollback_review(store, registry, scope, full_name, to_digest=to_digest)
        if (
            approval.review_digest != review.review_digest
            or approval.current_digest != review.current_digest
            or approval.target_digest != review.selected_digest
        ):
            raise LearningConflictError("rollback approval review is stale")
        if review.selected_digest is None or approval.target_digest is None:
            _ensure_current_disabled(
                store,
                registry,
                scope,
                app,
                full_name,
                operator=operator,
                reason="rollback_no_compatible_target",
            )
            return RollbackOutcome(
                enabled=False,
                name=full_name,
                scope_hash=scope_value,
                active_digest=active_pointer_digest(registry, scope, app, full_name),
                target_digest=None,
                reason=review.reason or "no_previously_reviewed_compatible_digest",
                review_digest=review.review_digest,
            )
        target = review.selected_digest
        target_row = next(
            (
                row
                for row in store.learned_bundles(scope_hash=scope_value, app=app, name=full_name)
                if str(row["digest"]) == target
            ),
            None,
        )
        if target_row is None or str(target_row["status"]) not in ("SUPERSEDED", "ROLLED_BACK"):
            _ensure_current_disabled(
                store,
                registry,
                scope,
                app,
                full_name,
                operator=operator,
                reason="rollback_target_not_previously_reviewed",
            )
            return RollbackOutcome(
                enabled=False,
                name=full_name,
                scope_hash=scope_value,
                active_digest=active_pointer_digest(registry, scope, app, full_name),
                target_digest=target,
                reason="target_not_previously_reviewed",
                review_digest=review.review_digest,
            )
        try:
            store.load_proposal_payload(target)
            target_bundle = registry.load(target, scope)
            if target_bundle.name != full_name or target_bundle.app != app:
                raise KnowledgeError("target identity differs")
            if review.current_digest is not None:
                try:
                    current_bundle = registry.load(review.current_digest, scope)
                    if not _fingerprint_compatible(
                        current_bundle.map.fingerprint, target_bundle.map.fingerprint
                    ):
                        raise KnowledgeError("fingerprint incompatible")
                except KnowledgeError:
                    # A disabled/unreadable current bundle may still be
                    # compared via registry history below; if not, fail closed.
                    history = [
                        item
                        for item in registry.history(scope, app, full_name)
                        if item.digest == review.current_digest
                    ]
                    if history and not _fingerprint_compatible(
                        history[0].map.fingerprint, target_bundle.map.fingerprint
                    ):
                        raise
            active = registry.rollback(
                scope=scope,
                app=app,
                name=full_name,
                operator=operator,
                to_digest=target,
            )
        except KnowledgeError:
            _ensure_current_disabled(
                store,
                registry,
                scope,
                app,
                full_name,
                operator=operator,
                reason="rollback_target_incompatible_or_unavailable",
            )
            return RollbackOutcome(
                enabled=False,
                name=full_name,
                scope_hash=scope_value,
                active_digest=active_pointer_digest(registry, scope, app, full_name),
                target_digest=target,
                reason="rollback_target_incompatible_or_unavailable",
                review_digest=review.review_digest,
            )
        if (
            active.digest != target
            or active_pointer_digest(registry, scope, app, full_name) != target
        ):
            raise LearningIntegrityError("rollback active pointer verification failed")
        if review.current_digest is not None and review.current_digest != target:
            for row in store.learned_bundles(scope_hash=scope_value, app=app, name=full_name):
                if str(row["digest"]) == review.current_digest:
                    store.set_learned_bundle_status(
                        scope_hash=scope_value,
                        app=app,
                        name=full_name,
                        digest=review.current_digest,
                        status="ROLLED_BACK",
                        reason="rolled_back_by_operator",
                    )
        store.set_learned_bundle_status(
            scope_hash=scope_value,
            app=app,
            name=full_name,
            digest=target,
            status="ACTIVE",
            reason="rolled_back_by_operator",
        )
        with contextlib.suppress(Exception):
            summary = store.proposal_summary(target)
            if summary.status in ("PUBLISHED", "DISABLED", "ROLLED_BACK"):
                store.set_proposal_status(target, "PUBLISHED")
        return RollbackOutcome(
            enabled=True,
            name=full_name,
            scope_hash=scope_value,
            active_digest=target,
            target_digest=target,
            reason="rolled_back_to_reviewed_compatible_digest",
            review_digest=review.review_digest,
        )
