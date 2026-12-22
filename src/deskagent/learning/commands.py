"""Operator command registration for ``deskagent learn ...`` (ticket 13).

Ticket 14 wires :func:`register_commands` into the ticket-12 CLI and supplies a
real trusted :class:`LearningOperator` (foreground TTY on Linux or signed native
host on macOS).  Unit tests use a fake operator that records display lines and
returns typed approvals; nothing here accepts a bare boolean approval.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..contracts.types import Scope
from ..knowledge.registry import KnowledgeOperator, KnowledgeRegistry, local_operator, scope_hash
from .capture import (
    CaptureConsent,
    CaptureIndicator,
    CaptureManager,
    CaptureSession,
    LearningError,
    LearningStore,
    LearningValidationError,
    mint_capture_consent,
)
from .mine import load_proposal
from .promote import (
    LearningApproval,
    MacHostLearningApprover,
    PromotionReview,
    approve_and_promote,
    build_promotion_review,
)
from .replay import ReplayBackend, replay_proposal
from .rollback import (
    RollbackApproval,
    RollbackReview,
    build_rollback_review,
    disable_learned_skill,
    mint_rollback_approval,
    rollback_learned_skill,
)

__all__ = [
    "EXIT_BLOCKED",
    "EXIT_CANCELLED",
    "EXIT_FAILURE",
    "EXIT_INVALID",
    "EXIT_NEEDS_REVIEW",
    "EXIT_VERIFIED",
    "LearningOperator",
    "MacHostLearningOperator",
    "register_commands",
]

EXIT_VERIFIED = 0
EXIT_INVALID = 2
EXIT_BLOCKED = 3
EXIT_NEEDS_REVIEW = 4
EXIT_FAILURE = 5
EXIT_CANCELLED = 130


def _safe_lines(lines: Sequence[str]) -> list[str]:
    return [line.replace("\x00", "")[:512] for line in lines]


class LearningOperator:
    """Trusted local operator boundary used by ticket-13 commands.

    A production ticket-14 implementation overrides :meth:`begin_capture`,
    :meth:`run_capture` and :meth:`request_promotion` / :meth:`request_rollback`
    with the trusted foreground TTY or signed macOS host surface; the default
    methods fail closed (no consent/approval) rather than approving silently.
    """

    def __init__(
        self,
        *,
        store_root: str | Path,
        knowledge: KnowledgeRegistry,
        scope: Scope,
        profile: str,
        replay_backend: ReplayBackend | None = None,
        knowledge_operator: KnowledgeOperator | None = None,
        clock: Callable[[], datetime] | None = None,
        now_ns: Callable[[], int] | None = None,
    ) -> None:
        if not isinstance(knowledge, KnowledgeRegistry):
            raise LearningValidationError("learning operator requires a KnowledgeRegistry")
        if not isinstance(scope, Scope):
            raise LearningValidationError("learning operator requires a validated Scope")
        self.store_root = Path(store_root)
        self.knowledge = knowledge
        self.scope = scope
        self.profile = profile
        self._replay_backend = replay_backend
        self._knowledge_operator = knowledge_operator
        self._clock = clock or (lambda: datetime.now(UTC))
        self._now_ns = now_ns or (lambda: 0)
        self.outputs: list[str] = []
        self._store: LearningStore | None = None

    def store(self) -> LearningStore:
        if self._store is None or self._store.closed:
            self._store = LearningStore(self.store_root, clock=self._clock)
        return self._store

    def display(self, text: str) -> None:
        self.outputs.append(text)
        print(text)

    def indicator_changed(self, indicator: CaptureIndicator) -> None:
        self.display(indicator.text())

    def profile_scope(self, profile: str) -> Scope:
        del profile
        return self.scope

    def begin_capture(self, profile: str) -> CaptureConsent | None:
        """Trusted explicit per-session consent; default denies capture."""
        del profile
        return None

    def issue_capture_consent(self, profile: str, *, channel: str) -> CaptureConsent:
        scope = self.profile_scope(profile)
        return mint_capture_consent(
            profile=profile,
            scope=scope,
            channel=channel,
            now_utc=self._clock(),
        )

    def run_capture(self, profile: str, session: CaptureSession) -> int:
        """Run one operator session with ``RuntimePorts.capture=session``."""
        del profile, session
        return EXIT_VERIFIED

    def replay_backend(self) -> ReplayBackend | None:
        return self._replay_backend

    def operator_capability(self) -> KnowledgeOperator:
        if self._knowledge_operator is None:
            self._knowledge_operator = local_operator()
        return self._knowledge_operator

    def contract_registry(self) -> Any | None:
        return None

    def known_checks(self) -> Any | None:
        return None

    def request_promotion(self, review: PromotionReview) -> LearningApproval | None:
        """Trusted promotion approval; default denies until a channel overrides."""
        del review
        return None

    def request_rollback(self, review: RollbackReview) -> RollbackApproval | None:
        """Trusted rollback approval; default denies until a channel overrides."""
        del review
        return None

    def close(self) -> None:
        if self._store is not None:
            self._store.close()
            self._store = None


class MacHostLearningOperator(LearningOperator):
    """Ticket-13 handoff boundary: route learning approval to the signed host."""

    def __init__(
        self,
        *,
        bridge: Any,
        store_root: str | Path,
        knowledge: KnowledgeRegistry,
        scope: Scope,
        profile: str,
        replay_backend: ReplayBackend | None = None,
        knowledge_operator: KnowledgeOperator | None = None,
        clock: Callable[[], datetime] | None = None,
        now_ns: Callable[[], int] | None = None,
        review_cost_micro_usd: int = 0,
        review_duration_ns: int = 0,
        channel: str = "mac-native-host",
    ) -> None:
        super().__init__(
            store_root=store_root,
            knowledge=knowledge,
            scope=scope,
            profile=profile,
            replay_backend=replay_backend,
            knowledge_operator=knowledge_operator,
            clock=clock,
            now_ns=now_ns,
        )
        self.bridge = bridge
        self.approver = MacHostLearningApprover(bridge, now_ns=now_ns)
        self.review_cost_micro_usd = review_cost_micro_usd
        self.review_duration_ns = review_duration_ns
        self.channel = channel

    def begin_capture(self, profile: str) -> CaptureConsent | None:
        scope = self.profile_scope(profile)
        scope_value = scope_hash(scope)
        body = self.approver._request(
            operation="learn.capture",
            account=scope.account,
            target=profile,
            diff="Enable value-free verified-demonstration capture for one session only",
            resolved_values={
                "profile": profile,
                "scope_hash": scope_value,
                "mode": "per-session-7day",
            },
            resource_version="learning-v1",
            task_id=scope_value[:32],
            operation_digest=hashlib.sha256(
                f"learn.capture\x00{profile}\x00{scope_value}".encode()
            ).hexdigest(),
            intent_digest=hashlib.sha256(
                f"capture-consent\x00{profile}\x00{scope_value}".encode()
            ).hexdigest(),
        )
        if body is None:
            return None
        return self.issue_capture_consent(profile, channel=self.channel)

    def request_promotion(self, review: PromotionReview) -> LearningApproval | None:
        return self.approver.request(
            review,
            review_cost_micro_usd=self.review_cost_micro_usd,
            review_duration_ns=self.review_duration_ns,
        )

    def request_rollback(self, review: RollbackReview) -> RollbackApproval | None:
        body = self.approver._request(
            operation="learn.rollback",
            account=self.scope.account,
            target=review.name,
            diff=review.display_text,
            resolved_values={
                "scope_hash": review.scope_hash,
                "current_digest": review.current_digest or "-",
                "target_digest": review.selected_digest or "-",
                "review_digest": review.review_digest,
            },
            resource_version="learned",
            task_id=review.review_digest[:32],
            operation_digest=hashlib.sha256(
                f"learn.rollback\x00{review.scope_hash}\x00{review.name}".encode()
            ).hexdigest(),
            intent_digest=review.review_digest,
        )
        if body is None:
            return None
        return mint_rollback_approval(review, channel=self.channel)


def _emit(operator: LearningOperator, lines: Sequence[str]) -> None:
    for line in _safe_lines(lines):
        operator.display(line)


def _handle_capture(args: argparse.Namespace, operator: LearningOperator) -> int:
    profile = str(getattr(args, "profile", ""))
    if not profile:
        _emit(operator, ["capture refused: --profile is required"])
        return EXIT_INVALID
    try:
        consent = operator.begin_capture(profile)
        if not isinstance(consent, CaptureConsent):
            _emit(operator, ["capture refused: explicit local consent was not granted"])
            return EXIT_BLOCKED
        scope = operator.profile_scope(profile)
        manager = CaptureManager(
            operator.store_root,
            clock=operator._clock,
            now_ns=operator._now_ns,
            listener=operator.indicator_changed,
        )
        session = manager.begin(consent, scope=scope, profile=profile)
        _emit(operator, [session.indicator.text()])
        try:
            code = int(operator.run_capture(profile, session))
        finally:
            manager.close()
        _emit(operator, ["capture session closed; indicator OFF"])
        return code
    except LearningError as exc:
        _emit(operator, [f"capture blocked: {type(exc).__name__}"])
        return EXIT_BLOCKED
    except Exception as exc:
        _emit(operator, [f"capture failed: {type(exc).__name__}"])
        return EXIT_FAILURE


def _handle_candidates(args: argparse.Namespace, operator: LearningOperator) -> int:
    del args
    try:
        store = operator.store()
        scope = operator.scope
        proposals = store.list_proposals(scope_hash=scope_hash(scope))
        if not proposals:
            _emit(operator, ["no learning candidates"])
            return EXIT_VERIFIED
        lines: list[str] = []
        for summary in proposals:
            lines.append(
                f"{summary.digest} name={summary.name} v{summary.version} "
                f"status={summary.status} scope={summary.scope_hash}"
            )
        _emit(operator, lines)
        return EXIT_VERIFIED
    except LearningError as exc:
        _emit(operator, [f"candidates blocked: {type(exc).__name__}"])
        return EXIT_BLOCKED


def _handle_test(args: argparse.Namespace, operator: LearningOperator) -> int:
    digest = str(getattr(args, "digest", ""))
    try:
        store = operator.store()
        proposal = load_proposal(store, digest)
        if proposal.scope_hash != scope_hash(operator.scope):
            _emit(operator, ["test refused: proposal belongs to another scope"])
            return EXIT_BLOCKED
        backend = operator.replay_backend()
        if backend is None:
            _emit(operator, ["test blocked: no trusted local replay backend configured"])
            return EXIT_BLOCKED
        try:
            result = asyncio.run(
                replay_proposal(
                    proposal,
                    scope=operator.scope,
                    store=store,
                    backend=backend,
                    now_utc=operator._clock(),
                )
            )
        except RuntimeError:
            # Already inside an event loop; caller should use replay_proposal.
            _emit(operator, ["test blocked: run learning test outside an active event loop"])
            return EXIT_BLOCKED
        summary = result.validation.to_dict()
        _emit(
            operator,
            [
                f"test status={result.status} digest={proposal.digest}",
                "positives "
                f"{summary['positives_passed']}/{summary['positives_total']} "
                "negatives "
                f"{summary['negatives_passed']}/{summary['negatives_total']} "
                "dry "
                f"{summary['dry_passed']}/{summary['dry_total']}",
            ]
            + ([f"failure: {item}" for item in result.validation.errors] or []),
        )
        return EXIT_VERIFIED if result.ok else EXIT_BLOCKED
    except LearningError as exc:
        _emit(operator, [f"test blocked: {type(exc).__name__}"])
        return EXIT_BLOCKED
    except Exception as exc:
        _emit(operator, [f"test failed: {type(exc).__name__}"])
        return EXIT_FAILURE


def _handle_approve(args: argparse.Namespace, operator: LearningOperator) -> int:
    digest = str(getattr(args, "digest", ""))
    try:
        store = operator.store()
        proposal = load_proposal(store, digest)
        review = build_promotion_review(proposal, store=store, scope=operator.scope)
        _emit(operator, [review.display_text])
        approval = operator.request_promotion(review)
        if not isinstance(approval, LearningApproval):
            _emit(operator, ["approve refused: typed trusted approval was not granted"])
            return EXIT_BLOCKED
        result = approve_and_promote(
            store,
            operator.knowledge,
            operator.scope,
            digest,
            approval=approval,
            operator=operator.operator_capability(),
            contract_registry=operator.contract_registry(),
            known_checks=operator.known_checks(),
            now_utc=operator._clock(),
        )
        _emit(
            operator,
            [
                f"published {result.name} v{result.version} digest={result.digest} "
                f"pointer={result.active_pointer} review_ref={result.review_ref}"
            ],
        )
        return EXIT_VERIFIED
    except LearningError as exc:
        _emit(operator, [f"approve blocked: {type(exc).__name__}"])
        return EXIT_BLOCKED
    except Exception as exc:
        _emit(operator, [f"approve failed: {type(exc).__name__}"])
        return EXIT_FAILURE


def _handle_disable(args: argparse.Namespace, operator: LearningOperator) -> int:
    name = str(getattr(args, "name", ""))
    reason = str(getattr(args, "reason", None) or "operator_disabled")
    try:
        store = operator.store()
        result = disable_learned_skill(
            store,
            operator.knowledge,
            operator.scope,
            name,
            reason=reason,
            operator=operator.operator_capability(),
        )
        _emit(
            operator,
            [
                f"disabled {result.name} digest={result.digest or '-'} "
                f"status={result.status} reason={result.reason}"
            ],
        )
        return EXIT_VERIFIED
    except LearningError as exc:
        _emit(operator, [f"disable blocked: {type(exc).__name__}"])
        return EXIT_BLOCKED
    except Exception as exc:
        _emit(operator, [f"disable failed: {type(exc).__name__}"])
        return EXIT_FAILURE


def _handle_rollback(args: argparse.Namespace, operator: LearningOperator) -> int:
    name = str(getattr(args, "name", ""))
    to_digest = getattr(args, "to", None)
    try:
        store = operator.store()
        review = build_rollback_review(
            store, operator.knowledge, operator.scope, name, to_digest=to_digest
        )
        _emit(operator, [review.display_text])
        approval = operator.request_rollback(review)
        if not isinstance(approval, RollbackApproval):
            _emit(operator, ["rollback refused: typed trusted approval was not granted"])
            return EXIT_BLOCKED
        outcome = rollback_learned_skill(
            store,
            operator.knowledge,
            operator.scope,
            name,
            approval=approval,
            operator=operator.operator_capability(),
            to_digest=to_digest,
            now_utc=operator._clock(),
        )
        _emit(
            operator,
            [
                f"rollback name={outcome.name} enabled={'yes' if outcome.enabled else 'no'} "
                f"active={outcome.active_digest or '-'} reason={outcome.reason}"
            ],
        )
        return EXIT_VERIFIED if outcome.enabled else EXIT_BLOCKED
    except LearningError as exc:
        _emit(operator, [f"rollback blocked: {type(exc).__name__}"])
        return EXIT_BLOCKED
    except Exception as exc:
        _emit(operator, [f"rollback failed: {type(exc).__name__}"])
        return EXIT_FAILURE


def register_commands(parser: argparse.ArgumentParser, operator: LearningOperator) -> None:
    """Register ``learn capture/candidates/test/approve/disable/rollback``.

    Ticket 14 calls this on the main ticket-12 parser before ``parse_args`` and
    passes a trusted :class:`LearningOperator` (or ``MacHostLearningOperator``).
    """
    if not isinstance(parser, argparse.ArgumentParser):
        raise LearningValidationError("register_commands requires an ArgumentParser")
    if not isinstance(operator, LearningOperator):
        raise LearningValidationError("register_commands requires a LearningOperator")
    sub = next(
        (action for action in parser._actions if isinstance(action, argparse._SubParsersAction)),
        None,
    )
    if sub is None:
        sub = parser.add_subparsers(dest="command", required=True)
    learn = sub.add_parser("learn", help="capture and review verified learned procedures")
    learn_sub = learn.add_subparsers(dest="learn_command", required=True)

    capture = learn_sub.add_parser("capture", help="start one consented capture session")
    capture.add_argument("--profile", required=True, help="allowlisted operator profile name")
    capture.set_defaults(handler=lambda args, **_: _handle_capture(args, operator))

    candidates = learn_sub.add_parser("candidates", help="list DRAFT/READY candidates")
    candidates.set_defaults(handler=lambda args, **_: _handle_candidates(args, operator))

    test = learn_sub.add_parser("test", help="run 10/5/5 guarded local replay for a digest")
    test.add_argument("digest")
    test.set_defaults(handler=lambda args, **_: _handle_test(args, operator))

    approve = learn_sub.add_parser("approve", help="approve and publish a READY digest")
    approve.add_argument("digest")
    approve.set_defaults(handler=lambda args, **_: _handle_approve(args, operator))

    disable = learn_sub.add_parser("disable", help="disable the active learned skill")
    disable.add_argument("name")
    disable.add_argument("--reason", default="operator_disabled")
    disable.set_defaults(handler=lambda args, **_: _handle_disable(args, operator))

    rollback = learn_sub.add_parser("rollback", help="restore a reviewed compatible digest")
    rollback.add_argument("name")
    rollback.add_argument("--to", default=None)
    rollback.set_defaults(handler=lambda args, **_: _handle_rollback(args, operator))
