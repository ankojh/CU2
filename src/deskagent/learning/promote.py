"""Typed operator approval and atomic publication through ticket 10 registry.

Only a READY proposal with fully re-validated 10/5/5 raw replay evidence and a
typed approval bound to reviewed digest/scope/review_digest can publish.  A
review digest binds the exact reviewed proposal plus replay report; stale
reviews and concurrent activation fail closed.  Publication installs through
``KnowledgeRegistry.install_bundle`` and atomically swaps the active pointer
with a compare-and-swap ``expected_active`` check in ticket 10's transaction.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import secrets
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from ..contracts.types import Scope
from ..drivers.desktop.macos import build_approval_body
from ..knowledge.registry import (
    KnowledgeOperator,
    KnowledgeRegistry,
    active_pointer_digest,
    scope_hash,
)
from ..knowledge.validate import (
    KnowledgeConflictError,
    KnowledgeError,
)
from ..state.db import FILE_MODE
from .capture import (
    LearningBlockedError,
    LearningConflictError,
    LearningError,
    LearningIntegrityError,
    LearningNotFoundError,
    LearningPermissionError,
    LearningStore,
    LearningValidationError,
)
from .mine import (
    ProposalDocument,
    compute_review_digest,
    lint_proposal,
    load_proposal,
    proposal_cost_summary,
    readable_proposal_review,
    verify_proposal_sources,
)
from .replay import ReplayValidation, validate_replay_report

__all__ = [
    "LearningApproval",
    "MacHostLearningApprover",
    "PromotionReview",
    "PublishResult",
    "approve_and_promote",
    "build_promotion_review",
    "mint_promotion_approval",
]

_APPROVAL_MINT = object()
_APPROVAL_CHANNELS = frozenset(
    {
        "linux-foreground-tty",
        "mac-native-host",
        "trusted-operator-channel",
        "test-fake-operator",
    }
)
_PROMOTION_LOCKS: dict[str, threading.RLock] = {}
_PROMOTION_LOCKS_GUARD = threading.Lock()
_PROMOTION_DEPTH = threading.local()


@dataclass(frozen=True)
class PromotionReview:
    """Typed review payload shown to the trusted operator channel."""

    digest: str
    review_digest: str
    scope_hash: str
    app: str
    name: str
    version: int
    account: str
    base_active_digest: str | None
    readable_changes: tuple[Mapping[str, Any], ...]
    bound_variables: tuple[Mapping[str, Any], ...]
    allowed_effects: tuple[str, ...]
    provenance: Mapping[str, Any]
    lint: Mapping[str, list[str]]
    tests: Mapping[str, Any]
    time_saved_per_task_ns: int
    display_text: str
    costs: Mapping[str, Mapping[str, int]] = field(default_factory=dict)


@dataclass(frozen=True)
class PublishResult:
    digest: str
    scope_hash: str
    app: str
    name: str
    version: int
    review_digest: str
    review_ref: str
    active_pointer: str


class LearningApproval:
    """Opaque typed approval bound to digest, scope and reviewed content."""

    __slots__ = (
        "_approval_id",
        "_channel",
        "_digest",
        "_review_cost_micro_usd",
        "_review_digest",
        "_review_duration_ns",
        "_scope_hash",
        "_token",
    )
    _digest: str
    _scope_hash: str
    _review_digest: str
    _channel: str
    _approval_id: str
    _review_cost_micro_usd: int
    _review_duration_ns: int

    def __init__(
        self,
        *,
        _mint: object | None = None,
        digest: str = "",
        scope_hash_value: str = "",
        review_digest: str = "",
        channel: str = "",
        approval_id: str = "",
        review_cost_micro_usd: int = 0,
        review_duration_ns: int = 0,
    ) -> None:
        if _mint is not _APPROVAL_MINT:
            raise LearningPermissionError(
                "learning approval must be issued by a trusted operator channel"
            )
        for label, value in (
            ("digest", digest),
            ("scope_hash", scope_hash_value),
            ("review_digest", review_digest),
        ):
            if (
                not isinstance(value, str)
                or len(value) != 64
                or any(char not in "0123456789abcdef" for char in value)
            ):
                raise LearningPermissionError(f"approval {label} must be lowercase sha256")
        if not isinstance(channel, str) or channel not in _APPROVAL_CHANNELS:
            raise LearningPermissionError("approval channel is not a trusted local channel")
        if type(review_cost_micro_usd) is not int or review_cost_micro_usd < 0:
            raise LearningPermissionError("approval review cost must be non-negative")
        if type(review_duration_ns) is not int or review_duration_ns < 0:
            raise LearningPermissionError("approval review duration must be non-negative")
        object.__setattr__(self, "_token", uuid.uuid4().hex)
        object.__setattr__(self, "_digest", digest)
        object.__setattr__(self, "_scope_hash", scope_hash_value)
        object.__setattr__(self, "_review_digest", review_digest)
        object.__setattr__(self, "_channel", channel)
        object.__setattr__(self, "_approval_id", approval_id or uuid.uuid4().hex)
        object.__setattr__(self, "_review_cost_micro_usd", review_cost_micro_usd)
        object.__setattr__(self, "_review_duration_ns", review_duration_ns)

    @property
    def digest(self) -> str:
        return str(object.__getattribute__(self, "_digest"))

    @property
    def scope_hash(self) -> str:
        return str(object.__getattribute__(self, "_scope_hash"))

    @property
    def review_digest(self) -> str:
        return str(object.__getattribute__(self, "_review_digest"))

    @property
    def channel(self) -> str:
        return str(object.__getattribute__(self, "_channel"))

    @property
    def approval_id(self) -> str:
        return str(object.__getattribute__(self, "_approval_id"))

    @property
    def review_cost_micro_usd(self) -> int:
        return int(object.__getattribute__(self, "_review_cost_micro_usd"))

    @property
    def review_duration_ns(self) -> int:
        return int(object.__getattribute__(self, "_review_duration_ns"))

    def __setattr__(self, name: str, value: Any) -> None:
        del name, value
        raise TypeError("LearningApproval is immutable")

    def __reduce__(self) -> Any:
        raise TypeError("LearningApproval cannot be serialized")

    def __copy__(self) -> LearningApproval:
        raise TypeError("LearningApproval cannot be copied")

    def __deepcopy__(self, memo: object) -> LearningApproval:
        del memo
        raise TypeError("LearningApproval cannot be copied")

    def __repr__(self) -> str:
        return "<LearningApproval trusted-channel bound>"


def mint_promotion_approval(
    review: PromotionReview,
    *,
    channel: str,
    review_cost_micro_usd: int = 0,
    review_duration_ns: int = 0,
) -> LearningApproval:
    """Mint a typed approval for one validated review from a trusted channel."""
    if not isinstance(review, PromotionReview):
        raise LearningPermissionError("promotion approval requires a validated review")
    return LearningApproval(
        _mint=_APPROVAL_MINT,
        digest=review.digest,
        scope_hash_value=review.scope_hash,
        review_digest=review.review_digest,
        channel=channel,
        review_cost_micro_usd=review_cost_micro_usd,
        review_duration_ns=review_duration_ns,
    )


def build_promotion_review(
    proposal: ProposalDocument,
    *,
    store: LearningStore,
    scope: Scope,
    replay_report: Mapping[str, Any] | None = None,
    replay_report_sha256: str | None = None,
) -> PromotionReview:
    if not isinstance(proposal, ProposalDocument):
        raise LearningValidationError("review requires a ProposalDocument")
    if not isinstance(scope, Scope) or scope_hash(scope) != proposal.scope_hash:
        raise LearningValidationError("review scope binding differs from proposal scope")
    verify_proposal_sources(store, proposal)
    report: Mapping[str, Any]
    if replay_report is None or replay_report_sha256 is None:
        try:
            loaded_report, loaded_sha = store.load_replay_report(proposal.digest)
        except LearningNotFoundError as exc:
            raise LearningBlockedError("replay evidence is missing") from exc
        report = loaded_report
        report_sha = loaded_sha
    else:
        report = replay_report
        report_sha = replay_report_sha256
    validation = validate_replay_report(proposal, report)
    if not validation.ok:
        raise LearningBlockedError("replay evidence is incomplete or failed")
    summary = store.proposal_summary(proposal.digest)
    if summary.status != "READY":
        raise LearningBlockedError("only READY proposals can be reviewed for publication")
    expected_review_digest = compute_review_digest(proposal, replay_report_sha256=report_sha)
    if summary.review_digest != expected_review_digest:
        raise LearningConflictError("stale review digest for proposal content")
    readable = readable_proposal_review(
        proposal,
        store=store,
        scope=scope,
        replay_report=report,
        replay_report_sha256=report_sha,
    )
    costs = proposal_cost_summary(store, proposal)
    account = scope.account
    effects = tuple(str(item) for item in readable.get("allowed_effects", []))
    changes = tuple(cast(list[Mapping[str, Any]], readable.get("readable_changes", [])))
    variables = tuple(cast(list[Mapping[str, Any]], readable.get("bound_variables", [])))
    display_changes = "; ".join(
        f"{item.get('step')}:{item.get('op')}:{item.get('anchor')}->{item.get('check')}"
        for item in changes
    )
    display_vars = ", ".join(f"{item.get('name')}:{item.get('type')}" for item in variables)
    saving = int(readable.get("time_saved", {}).get("per_task_duration_ns", 0))
    timing_text = (
        f"time_saved_per_task_ns={saving}" if saving >= 0 else f"slowdown_per_task_ns={-saving}"
    )
    display_text = (
        "Approve reviewed learned skill?\n"
        f"Skill: {proposal.name} v{proposal.version}\n"
        f"Account: {account}\n"
        f"Digest: {proposal.digest}\n"
        f"Scope: {proposal.scope_hash}\n"
        f"Review: {expected_review_digest}\n"
        f"Changes: {display_changes}\n"
        f"Bound variables: {display_vars}\n"
        f"Allowed effects: {', '.join(effects)}\n"
        f"Provenance: sources={len(proposal.provenance.source_task_ids)} "
        f"traces={len(proposal.provenance.trace_ids)} "
        f"map={proposal.provenance.map_source_name}@{proposal.provenance.map_source_version}\n"
        f"Replay: positives={validation.positives_passed}/{validation.positives_total} "
        f"negatives={validation.negatives_passed}/{validation.negatives_total} "
        f"dry={validation.dry_passed}/{validation.dry_total}\n"
        f"Costs (micro-USD/ns): capture={costs['capture']['cost_micro_usd']}/"
        f"{costs['capture']['duration_ns']} validation={costs['validation']['cost_micro_usd']}/"
        f"{costs['validation']['duration_ns']} review={costs['review']['cost_micro_usd']}/"
        f"{costs['review']['duration_ns']}\n"
        f"Timing: {timing_text}"
    )
    return PromotionReview(
        digest=proposal.digest,
        review_digest=expected_review_digest,
        scope_hash=proposal.scope_hash,
        app=proposal.app,
        name=proposal.name,
        version=proposal.version,
        account=account,
        base_active_digest=proposal.base_active_digest,
        readable_changes=changes,
        bound_variables=variables,
        allowed_effects=effects,
        provenance=dict(cast(Mapping[str, Any], readable.get("provenance", {}))),
        lint=cast(Mapping[str, list[str]], readable.get("lint", {})),
        tests=validation.to_dict(),
        time_saved_per_task_ns=saving,
        display_text=display_text,
        costs=costs,
    )


class MacHostLearningApprover:
    """Hand learned-procedure approval to the signed AppKit host's sheet."""

    def __init__(
        self,
        bridge: Any,
        *,
        now_ns: Callable[[], int] | None = None,
        timeout_s: float = 35.0,
        expires_s: float = 30.0,
    ) -> None:
        if bridge is None:
            raise LearningPermissionError("native host bridge is required on macOS")
        self.bridge = bridge
        self._now_ns = now_ns or (lambda: 0)
        self.timeout_s = float(timeout_s)
        self.expires_s = float(expires_s)

    def _request(
        self,
        *,
        operation: str,
        account: str,
        target: str,
        diff: str,
        resolved_values: Mapping[str, str],
        resource_version: str,
        task_id: str,
        operation_digest: str,
        intent_digest: str,
        epoch: int = 0,
    ) -> Mapping[str, Any] | None:
        prompt_id = str(uuid.uuid4())
        nonce = secrets.token_hex(32)
        body = build_approval_body(
            {
                "operation": operation,
                "account": account,
                "recipient": None,
                "target": target,
                "diff": diff,
                "amount": None,
                "resolved_values": dict(resolved_values),
                "resource_version": resource_version,
                "policy_revision": "learning-v1",
                "task_id": task_id,
                "epoch": epoch,
            },
            prompt_id=prompt_id,
            nonce_sha256=hashlib.sha256(nonce.encode("utf-8")).hexdigest(),
            expires_ns=int(self._now_ns() + self.expires_s * 1_000_000_000),
            operation_digest=operation_digest,
            intent_digest=intent_digest,
        )
        try:
            answer = self.bridge.call("approve", body, timeout_s=self.timeout_s)
        except Exception:
            return None
        if not isinstance(answer, Mapping):
            return None
        if answer.get("ok") is not True:
            return None
        if answer.get("nonce_sha256") != body["nonce_sha256"]:
            return None
        if answer.get("prompt_id") != prompt_id:
            return None
        if answer.get("display_sha256") != body["display_sha256"]:
            return None
        if type(answer.get("epoch")) is not int or answer.get("epoch") != epoch:
            return None
        if "expired" in answer and type(answer["expired"]) is not bool:
            return None
        if "invalidated" in answer and type(answer["invalidated"]) is not bool:
            return None
        if answer.get("expired") is True or answer.get("invalidated") is True:
            return None
        if answer.get("approved") is not True:
            return None
        return body

    def request(
        self,
        review: PromotionReview,
        *,
        review_cost_micro_usd: int = 0,
        review_duration_ns: int = 0,
    ) -> LearningApproval | None:
        if not isinstance(review, PromotionReview):
            raise LearningPermissionError("approval requires a validated promotion review")
        changes = "; ".join(
            f"{item.get('step')}:{item.get('op')}:{item.get('anchor')}->{item.get('check')}"
            for item in review.readable_changes
        )
        variables = ", ".join(
            f"{item.get('name')}:{item.get('type')}" for item in review.bound_variables
        )
        source_count = review.provenance.get("source_task_count")
        trace_count = review.provenance.get("trace_count")
        tests = review.tests
        costs = review.costs
        cost_text = ""
        if costs:
            cost_text = (
                " | costs(micro-USD/ns) capture={}/{}, validation={}/{}, review={}/{}".format(
                    costs.get("capture", {}).get("cost_micro_usd", 0),
                    costs.get("capture", {}).get("duration_ns", 0),
                    costs.get("validation", {}).get("cost_micro_usd", 0),
                    costs.get("validation", {}).get("duration_ns", 0),
                    costs.get("review", {}).get("cost_micro_usd", 0),
                    costs.get("review", {}).get("duration_ns", 0),
                )
            )
        timing = (
            f"time_saved_per_task_ns={review.time_saved_per_task_ns}"
            if review.time_saved_per_task_ns >= 0
            else f"slowdown_per_task_ns={-review.time_saved_per_task_ns}"
        )
        diff = (
            f"changes: {changes} | bound variables: {variables} | effects: "
            f"{', '.join(review.allowed_effects)} | provenance sources={source_count} "
            f"traces={trace_count} | replay positives={tests.get('positives_passed')}/"
            f"{tests.get('positives_total')} negatives={tests.get('negatives_passed')}/"
            f"{tests.get('negatives_total')} dry={tests.get('dry_passed')}/"
            f"{tests.get('dry_total')} | {timing}{cost_text}"
        )
        body = self._request(
            operation="learn.approve",
            account=review.account,
            target=review.name,
            diff=diff,
            resolved_values={
                "digest": review.digest,
                "scope_hash": review.scope_hash,
                "review_digest": review.review_digest,
            },
            resource_version=f"v{review.version}",
            task_id=review.digest[:32],
            operation_digest=hashlib.sha256(
                f"learn.approve\x00{review.digest}\x00{review.scope_hash}".encode()
            ).hexdigest(),
            intent_digest=review.review_digest,
        )
        if body is None:
            return None
        return mint_promotion_approval(
            review,
            channel="mac-native-host",
            review_cost_micro_usd=review_cost_micro_usd,
            review_duration_ns=review_duration_ns,
        )


@contextlib.contextmanager
def _promotion_lock(root: Path) -> Iterator[None]:
    root_text = str(root)
    with _PROMOTION_LOCKS_GUARD:
        thread_lock = _PROMOTION_LOCKS.setdefault(root_text, threading.RLock())
    with thread_lock:
        depths = getattr(_PROMOTION_DEPTH, "depths", None)
        if depths is None:
            depths = {}
            _PROMOTION_DEPTH.depths = depths
        current = int(depths.get(root_text, 0))
        if current > 0:
            depths[root_text] = current + 1
            try:
                yield
            finally:
                depths[root_text] = current
            return
        lock_path = root / "promote.lock"
        if lock_path.is_symlink():
            raise LearningPermissionError("promotion lock must not be a symlink")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(lock_path, flags, FILE_MODE)
        except OSError as exc:
            raise LearningPermissionError("unable to open promotion lock") from exc
        try:
            try:
                os.fchmod(fd, FILE_MODE)
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError as exc:
                raise LearningPermissionError("unable to lock promotion") from exc
            depths[root_text] = 1
            try:
                yield
            finally:
                depths[root_text] = 0
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


@dataclass(frozen=True)
class _VerifiedReady:
    proposal: ProposalDocument
    review_digest: str
    report_sha256: str
    validation: ReplayValidation


def _verify_ready(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    digest: str,
    *,
    now_utc: datetime | None = None,
) -> _VerifiedReady:
    proposal = load_proposal(store, digest)
    if scope_hash(scope) != proposal.scope_hash:
        raise LearningPermissionError("proposal belongs to another scope")
    verify_proposal_sources(store, proposal, now_utc=now_utc)
    summary = store.proposal_summary(digest)
    if summary.status != "READY":
        raise LearningBlockedError("only READY proposals can be approved")
    lint = lint_proposal(proposal, scope=scope)
    if not lint.ok:
        raise LearningBlockedError("proposal lint failed at approval time")
    report, report_sha = store.load_replay_report(digest)
    validation = validate_replay_report(proposal, report)
    if not validation.ok:
        raise LearningBlockedError("replay evidence failed re-validation")
    review_digest = compute_review_digest(proposal, replay_report_sha256=report_sha)
    if summary.review_digest != review_digest:
        raise LearningConflictError("stale review digest")
    pending = store.pending_revocations(
        scope_hash=proposal.scope_hash, app=proposal.app, name=proposal.name
    )
    if pending:
        raise LearningBlockedError("reconciliation is required before publication")
    current_active = active_pointer_digest(registry, scope, proposal.app, proposal.name)
    if current_active != proposal.base_active_digest:
        raise LearningConflictError("stale review: active pointer changed since review")
    return _VerifiedReady(
        proposal=proposal,
        review_digest=review_digest,
        report_sha256=report_sha,
        validation=validation,
    )


def approve_and_promote(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    digest: str,
    *,
    approval: LearningApproval,
    operator: KnowledgeOperator,
    contract_registry: Any | None = None,
    known_checks: Any | None = None,
    now_utc: datetime | None = None,
) -> PublishResult:
    """Atomically install and activate one READY proposal through ticket 10."""
    if not isinstance(store, LearningStore):
        raise LearningValidationError("promotion requires a LearningStore")
    if not isinstance(registry, KnowledgeRegistry):
        raise LearningValidationError("promotion requires a KnowledgeRegistry")
    if not isinstance(scope, Scope):
        raise LearningValidationError("promotion requires a validated Scope")
    if not isinstance(operator, KnowledgeOperator):
        raise LearningPermissionError("publication requires a local KnowledgeOperator")
    if not isinstance(approval, LearningApproval):
        raise LearningPermissionError("publication requires a typed LearningApproval")
    if digest != approval.digest or scope_hash(scope) != approval.scope_hash:
        raise LearningPermissionError("approval is bound to a different digest or scope")
    with _promotion_lock(store.root):
        verified = _verify_ready(store, registry, scope, digest, now_utc=now_utc)
        proposal = verified.proposal
        if approval.review_digest != verified.review_digest:
            raise LearningConflictError("approval review digest is stale")
        if approval.digest != proposal.digest or approval.scope_hash != proposal.scope_hash:
            raise LearningPermissionError("approval binding mismatch")
        review_ref = f"learning:{verified.review_digest[:32]}"
        try:
            installed = registry.install_bundle(
                proposal.map,
                proposal.rules,
                proposal.skill,
                scope=scope,
                operator=operator,
                review_ref=review_ref,
                prior_digest=proposal.base_active_digest,
                contract_registry=contract_registry,
                known_checks=known_checks,
            )
        except KnowledgeError as exc:
            raise LearningBlockedError("registry refused learned bundle installation") from exc
        if installed.digest != proposal.digest:
            raise LearningIntegrityError("installed bundle digest differs from approved digest")
        if installed.review_ref != review_ref:
            raise LearningIntegrityError("installed review reference mismatch")
        verify_proposal_sources(store, proposal, now_utc=now_utc)
        try:
            active = registry.activate(
                proposal.digest,
                scope=scope,
                operator=operator,
                expected_active=proposal.base_active_digest,
            )
        except KnowledgeConflictError as exc:
            raise LearningConflictError(
                "concurrent activation or stale review during publication"
            ) from exc
        except KnowledgeError as exc:
            raise LearningBlockedError("registry refused atomic activation") from exc
        if active.digest != proposal.digest or active.status.value != "ACTIVE":
            raise LearningIntegrityError("active pointer did not advance to approved digest")
        if active_pointer_digest(registry, scope, proposal.app, proposal.name) != proposal.digest:
            raise LearningIntegrityError("active pointer verification failed")
        try:
            store.supersede_active_bundles(
                scope_hash=proposal.scope_hash,
                app=proposal.app,
                name=proposal.name,
                active_digest=proposal.digest,
            )
            store.add_learned_bundle(
                name=proposal.name,
                app=proposal.app,
                scope_hash=proposal.scope_hash,
                digest=proposal.digest,
                proposal_digest=proposal.digest,
                review_digest=verified.review_digest,
                review_ref=review_ref,
                trace_ids=proposal.provenance.trace_ids,
                source_task_ids=proposal.provenance.source_task_ids,
                status="ACTIVE",
            )
            store.set_proposal_status(
                proposal.digest, "PUBLISHED", review_digest=verified.review_digest
            )
            store.record_cost(
                "review",
                scope_hash=proposal.scope_hash,
                cost_micro_usd=approval.review_cost_micro_usd,
                duration_ns=approval.review_duration_ns,
                ref=proposal.digest,
                now_utc=now_utc,
            )
        except LearningError:
            # The active pointer already changed; record pending review so a
            # restart fails closed instead of losing the learned provenance.
            with contextlib.suppress(Exception):
                store.add_learned_bundle(
                    name=proposal.name,
                    app=proposal.app,
                    scope_hash=proposal.scope_hash,
                    digest=proposal.digest,
                    proposal_digest=proposal.digest,
                    review_digest=verified.review_digest,
                    review_ref=review_ref,
                    trace_ids=proposal.provenance.trace_ids,
                    source_task_ids=proposal.provenance.source_task_ids,
                    status="DISABLED_PENDING_REVIEW",
                )
                store.set_learned_bundle_status(
                    scope_hash=proposal.scope_hash,
                    app=proposal.app,
                    name=proposal.name,
                    digest=proposal.digest,
                    status="DISABLED_PENDING_REVIEW",
                    reason="post_publish_metadata_failed",
                )
            with contextlib.suppress(Exception):
                guard = registry.new_runtime_guard(scope)
                registry.disable(
                    proposal.digest,
                    scope=scope,
                    reason="post_publish_metadata_failed",
                    capability=guard,
                )
            raise
        return PublishResult(
            digest=proposal.digest,
            scope_hash=proposal.scope_hash,
            app=proposal.app,
            name=proposal.name,
            version=proposal.version,
            review_digest=verified.review_digest,
            review_ref=review_ref,
            active_pointer=proposal.digest,
        )
