"""Crash recovery and independent reconciliation of unresolved receipts.

``recover(scope)`` never replays a write.  PREPARED receipts are abandoned by
the ticket-04 journal; ISSUING/ACK/UNCERTAIN receipts are reconciled only from
explicit independent evidence (`verified` proves completion, `absent` proves
the target is still absent) and otherwise moved to durable BLOCKED review
state.  No journal mutation occurs after a cancellation/stop latch is set.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts.errors import ErrorCode, StopRequested
from ..contracts.types import Scope, is_resource_ref
from ..state import JournalError
from ..state.receipts import (
    ActionState,
    Journal,
    Receipt,
    scope_id_of,
)
from .lease import SessionLease, SessionLeaseError, acquire_session_lock

__all__ = [
    "Issue",
    "RecoveryResult",
    "recover",
    "recover_with_report",
]


@dataclass(frozen=True)
class Issue:
    """One unresolved action issue discovered or left by crash recovery."""

    action_id: str
    run_id: str
    state: str
    code: str
    reason: str
    evidence_ref: str | None = None
    requires_review: bool = True
    disposition: str = "requires_review"
    receipt_state: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "run_id": self.run_id,
            "state": self.state,
            "code": self.code,
            "reason": self.reason,
            "evidence_ref": self.evidence_ref,
            "requires_review": self.requires_review,
            "disposition": self.disposition,
            "receipt_state": self.receipt_state,
        }


@dataclass(frozen=True)
class RecoveryResult:
    """Detailed outcome of one recovery pass (issues are still unresolved)."""

    scope_id: str
    abandoned: tuple[str, ...]
    resolved: tuple[Issue, ...]
    issues: tuple[Issue, ...]
    skipped_due_to_stop: bool = False


def _is_stopped(stop: Any | None) -> bool:
    if stop is None:
        return False
    stopped = getattr(stop, "stopped", None)
    if stopped is True:
        return True
    check = getattr(stop, "check", None)
    if callable(check):
        epoch = getattr(stop, "epoch", None)
        try:
            if type(epoch) is int:
                check(epoch)
            else:
                check()
        except StopRequested:
            return True
        except Exception:
            return False
    return False


_MISSING = object()


class _InvalidProof(Exception):
    pass


def _proof_field(source: Any, name: str, default: Any = _MISSING) -> Any:
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)


def _proof_bool(source: Any, name: str) -> bool | None:
    value = _proof_field(source, name, None)
    if value is None:
        return None
    if type(value) is not bool:
        raise _InvalidProof(name)
    return value


def _proof_text(token: Any) -> str | None:
    if token is None or token is _MISSING:
        return None
    if isinstance(token, str):
        return token.strip().lower()
    value = getattr(token, "value", None)
    if isinstance(value, str):
        return value.strip().lower()
    raise _InvalidProof("status")


def _proof_identities(source: Any, expected_action_id: str | None) -> bool:
    values: list[str] = []
    for key in ("action_id", "receipt_id"):
        value = _proof_field(source, key, None)
        if value is None:
            continue
        if not isinstance(value, str) or not value:
            return False
        values.append(value)
    if len(set(values)) > 1:
        return False
    return not (
        expected_action_id is not None and any(value != expected_action_id for value in values)
    )


def parse_reconcile_proof(
    value: Any,
    *,
    expected_action_id: str | None = None,
) -> tuple[str, str] | None:
    """Parse explicit independent proof of completion/absence, failing closed.

    Only an explicit ``verified``/``complete`` proof (or ``confirmed is True``)
    with a safe evidence ref can prove completion, and only an explicit
    ``absent`` proof (or ``proven_absent``/``absent is True``) can prove
    absence.  Transport success (``ok``), failure (``failed``), possible/unknown
    effects, missing evidence, contradictory signals, non-boolean claims and
    mismatched action/receipt identities are rejected.
    """
    if value is None:
        return None
    # Toolkit-style ToolOutcome: only a matching VERIFIED durable receipt with
    # a confirmed result and safe evidence ref is acceptable.
    if not isinstance(value, Mapping):
        inner_receipt = getattr(value, "receipt", None)
        inner_result = getattr(value, "result", None)
        if inner_receipt is not None and inner_result is not None:
            receipt_id = getattr(inner_receipt, "id", None)
            if not isinstance(receipt_id, str) or not receipt_id:
                return None
            if expected_action_id is not None and receipt_id != expected_action_id:
                return None
            state_raw = getattr(inner_receipt, "state", None)
            state_text = str(getattr(state_raw, "value", state_raw)).upper()
            if state_text != "VERIFIED":
                return None
            result_action_id = getattr(inner_result, "action_id", None)
            if result_action_id is not None and result_action_id != receipt_id:
                return None
            status_text = _proof_text(getattr(inner_result, "status", None))
            effect_text = _proof_text(getattr(inner_result, "effect", None))
            if status_text != "ok" or effect_text != "confirmed":
                return None
            evidence = getattr(inner_result, "evidence_ref", None)
            receipt_ref = getattr(inner_receipt, "check_ref", None)
            if not isinstance(evidence, str) or not is_resource_ref(evidence):
                return None
            if not isinstance(receipt_ref, str) or not is_resource_ref(receipt_ref):
                return None
            if receipt_ref != evidence:
                return None
            return ("verified", evidence)
    try:
        if not _proof_identities(value, expected_action_id):
            return None
        evidence = _proof_field(value, "evidence_ref", None)
        if not isinstance(evidence, str) or not is_resource_ref(evidence):
            return None
        check_ref = _proof_field(value, "check_ref", None)
        if check_ref is not None and check_ref != evidence:
            return None
        confirmed = _proof_bool(value, "confirmed")
        proven_absent = _proof_bool(value, "proven_absent")
        absent_flag = _proof_bool(value, "absent")
        status_text = _proof_text(_proof_field(value, "status", None))
        outcome_text = _proof_text(_proof_field(value, "outcome", None))
        if status_text is not None and outcome_text is not None and status_text != outcome_text:
            return None
        verb = status_text if status_text is not None else outcome_text
        verified_tokens = {"verified", "complete", "completed", "confirmed"}
        absent_tokens = {"absent"}
        verified_signal = confirmed is True or (verb in verified_tokens)
        absent_signal = proven_absent is True or absent_flag is True or verb in absent_tokens
        if verified_signal and absent_signal:
            return None
        if not verified_signal and not absent_signal:
            return None
        effect_raw = _proof_field(value, "effect", None)
        effect_text = _proof_text(effect_raw)
        if verified_signal:
            if confirmed is False or (verb is not None and verb not in verified_tokens):
                return None
            if proven_absent is True or absent_flag is True:
                return None
            if proven_absent is False or absent_flag is False:
                return None
            if effect_text is not None and effect_text != "confirmed":
                return None
            return ("verified", evidence)
        # Explicit proven absence.
        if proven_absent is False or absent_flag is False:
            return None
        if confirmed is True or (verb is not None and verb not in absent_tokens):
            return None
        if effect_text is not None and effect_text != "none":
            return None
        return ("absent", evidence)
    except _InvalidProof:
        return None


def _call_reconciler(
    reconciler: Callable[..., Any],
    receipt: Receipt,
    *,
    action_id: str,
) -> Any:
    result = reconciler(receipt)
    if inspect.isawaitable(result):

        async def _await_it() -> Any:
            return await result

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(_await_it())
        close = getattr(result, "close", None)
        if callable(close):
            close()
        raise JournalError("async reconciler cannot run inside a running event loop")
    return result


def recover(
    scope: Scope | str,
    *,
    journal: Journal | None = None,
    reconciler: Callable[[Receipt], Any] | None = None,
    reconcilers: Mapping[str, Callable[[Receipt], Any]] | None = None,
    stop: Any | None = None,
    operator_review: bool = False,
    lease_path: str | Path | None = None,
    lease: SessionLease | None = None,
) -> list[Issue]:
    """Recover unresolved receipts for *scope* and return unresolved issues."""
    report = recover_with_report(
        scope,
        journal=journal,
        reconciler=reconciler,
        reconcilers=reconcilers,
        stop=stop,
        operator_review=operator_review,
        lease_path=lease_path,
        lease=lease,
    )
    return list(report.issues)


def recover_with_report(
    scope: Scope | str,
    *,
    journal: Journal | None = None,
    reconciler: Callable[[Receipt], Any] | None = None,
    reconcilers: Mapping[str, Callable[[Receipt], Any]] | None = None,
    stop: Any | None = None,
    operator_review: bool = False,
    lease_path: str | Path | None = None,
    lease: SessionLease | None = None,
) -> RecoveryResult:
    """Like :func:`recover` but also reports receipts resolved this pass."""
    if not isinstance(scope, (Scope, str)):
        raise TypeError("recover requires a Scope or opaque scope id")
    scope_id = scope_id_of(scope)
    active_lease = lease
    owns_lease = False
    if active_lease is None and lease_path is not None:
        try:
            active_lease = acquire_session_lock(lease_path, owner="recover")
            owns_lease = True
        except SessionLeaseError:
            issue = Issue(
                action_id="scope",
                run_id="scope",
                state="BLOCKED",
                code=ErrorCode.BLOCKED.value,
                reason="session_locked",
                requires_review=True,
                disposition="session_locked",
            )
            return RecoveryResult(
                scope_id=scope_id,
                abandoned=(),
                resolved=(),
                issues=(issue,),
            )
    created_journal = False
    active_journal = journal
    try:
        if active_journal is None:
            active_journal = Journal(allowed_roots=())
            created_journal = True
        if _is_stopped(stop):
            unresolved = active_journal.unresolved(scope)
            initial_issues = tuple(
                Issue(
                    action_id=receipt.id,
                    run_id=receipt.run_id,
                    state=receipt.state.value,
                    code=ErrorCode.INTERRUPTED.value,
                    reason="recovery_after_cancellation",
                    requires_review=True,
                    disposition="skipped_due_to_stop",
                    receipt_state=receipt.state.value,
                )
                for receipt in unresolved
            )
            return RecoveryResult(
                scope_id=scope_id,
                abandoned=(),
                resolved=(),
                issues=initial_issues,
                skipped_due_to_stop=True,
            )
        try:
            recovery_report = active_journal.recover(scope)
        except JournalError:
            recovery_report = None
        unresolved = (
            list(recovery_report.unresolved)
            if recovery_report is not None
            else active_journal.unresolved(scope)
        )
        abandoned = (
            tuple(receipt.id for receipt in recovery_report.abandoned)
            if recovery_report is not None
            else ()
        )
        resolved: list[Issue] = []
        issues: list[Issue] = []
        for receipt in unresolved:
            if _is_stopped(stop):
                issues.append(
                    Issue(
                        action_id=receipt.id,
                        run_id=receipt.run_id,
                        state=receipt.state.value,
                        code=ErrorCode.INTERRUPTED.value,
                        reason="recovery_after_cancellation",
                        requires_review=True,
                        disposition="skipped_due_to_stop",
                        receipt_state=receipt.state.value,
                    )
                )
                continue
            current = receipt
            try:
                current = active_journal.get_receipt(receipt.id)
            except JournalError:
                current = receipt
            if current.state == ActionState.BLOCKED:
                # BLOCKED requires explicit operator review to resolve.
                if operator_review and reconciler is not None:
                    pass
                else:
                    issues.append(
                        Issue(
                            action_id=current.id,
                            run_id=current.run_id,
                            state=current.state.value,
                            code=ErrorCode.BLOCKED.value,
                            reason="manual_reconciliation_required",
                            evidence_ref=current.check_ref,
                            requires_review=True,
                            disposition="requires_review",
                            receipt_state=current.state.value,
                        )
                    )
                    continue
            callback = reconciler
            if callback is None and reconcilers:
                if current.lane in reconcilers:
                    callback = reconcilers[current.lane]
                elif current.op in reconcilers:
                    callback = reconcilers[current.op]
                elif current.target_ref in reconcilers:
                    callback = reconcilers[current.target_ref]
            kind: str | None = None
            evidence: Any = None
            proof_from_mapping = True
            if callback is not None:
                try:
                    value = _call_reconciler(callback, current, action_id=current.id)
                    proof_from_mapping = isinstance(value, Mapping)
                    parsed = parse_reconcile_proof(value, expected_action_id=current.id)
                    if parsed is not None:
                        kind, evidence = parsed
                except Exception:
                    kind = None
            if kind in ("verified", "absent") and (
                not isinstance(evidence, str) or not is_resource_ref(evidence)
            ):
                kind = None
            # Re-fetch after any reconciler side effects (for example a driver
            # that advanced its own durable journal before returning proof).
            with contextlib.suppress(JournalError):
                current = active_journal.get_receipt(current.id)
            if kind == "verified" and isinstance(evidence, str):
                if current.state == ActionState.VERIFIED:
                    if current.check_ref == evidence:
                        resolved.append(
                            Issue(
                                action_id=current.id,
                                run_id=current.run_id,
                                state=current.state.value,
                                code=ErrorCode.OK.value,
                                reason="reconciled_complete",
                                evidence_ref=evidence,
                                requires_review=False,
                                disposition="verified",
                                receipt_state=current.state.value,
                            )
                        )
                        continue
                    kind = None
                elif proof_from_mapping and (
                    current.state
                    in (
                        ActionState.ISSUING,
                        ActionState.ACK,
                        ActionState.UNCERTAIN,
                    )
                    or (current.state == ActionState.BLOCKED and operator_review)
                ):
                    evidence_dict: dict[str, Any] = {
                        "read_back": True,
                        "evidence_ref": evidence,
                        "code": "OK",
                        "effect": "confirmed",
                        "outcome": "verified",
                    }
                    if current.state == ActionState.BLOCKED:
                        evidence_dict["operator_review"] = True
                    try:
                        updated = active_journal.advance(
                            current.id,
                            current.state,
                            ActionState.VERIFIED,
                            evidence_dict,
                        )
                    except (JournalError, Exception):
                        updated = current
                    if updated.state == ActionState.VERIFIED:
                        resolved.append(
                            Issue(
                                action_id=updated.id,
                                run_id=updated.run_id,
                                state=updated.state.value,
                                code=ErrorCode.OK.value,
                                reason="reconciled_complete",
                                evidence_ref=evidence,
                                requires_review=False,
                                disposition="verified",
                                receipt_state=updated.state.value,
                            )
                        )
                        continue
                    current = updated
                else:
                    kind = None
            elif (
                kind == "absent"
                and isinstance(evidence, str)
                and current.state != ActionState.BLOCKED
            ):
                if current.state == ActionState.FAILED:
                    if current.check_ref == evidence:
                        resolved.append(
                            Issue(
                                action_id=current.id,
                                run_id=current.run_id,
                                state=current.state.value,
                                code=ErrorCode.OK.value,
                                reason="reconciled_absent",
                                evidence_ref=evidence,
                                requires_review=False,
                                disposition="proven_absent",
                                receipt_state=current.state.value,
                            )
                        )
                        continue
                    kind = None
                elif proof_from_mapping and current.state in (
                    ActionState.ISSUING,
                    ActionState.ACK,
                    ActionState.UNCERTAIN,
                ):
                    try:
                        updated = active_journal.advance(
                            current.id,
                            current.state,
                            ActionState.FAILED,
                            {
                                "read_back": True,
                                "evidence_ref": evidence,
                                "reason": "failed",
                                "code": "OK",
                                "effect": "none",
                                "outcome": "failed",
                            },
                        )
                    except (JournalError, Exception):
                        updated = current
                    if updated.state == ActionState.FAILED:
                        resolved.append(
                            Issue(
                                action_id=updated.id,
                                run_id=updated.run_id,
                                state=updated.state.value,
                                code=ErrorCode.OK.value,
                                reason="reconciled_absent",
                                evidence_ref=evidence,
                                requires_review=False,
                                disposition="proven_absent",
                                receipt_state=updated.state.value,
                            )
                        )
                        continue
                    current = updated
            # Unknown outcome: fail closed into durable manual review, never replay.
            if _is_stopped(stop):
                issues.append(
                    Issue(
                        action_id=current.id,
                        run_id=current.run_id,
                        state=current.state.value,
                        code=ErrorCode.INTERRUPTED.value,
                        reason="recovery_after_cancellation",
                        requires_review=True,
                        disposition="skipped_due_to_stop",
                        receipt_state=current.state.value,
                    )
                )
                continue
            if current.state in (ActionState.ISSUING, ActionState.ACK, ActionState.UNCERTAIN):
                try:
                    updated = active_journal.advance(
                        current.id,
                        current.state,
                        ActionState.BLOCKED,
                        {
                            "reason": "manual_reconciliation_required",
                            "outcome": "blocked",
                        },
                    )
                    current = updated
                except (JournalError, Exception):
                    pass
            issues.append(
                Issue(
                    action_id=current.id,
                    run_id=current.run_id,
                    state=current.state.value,
                    code=ErrorCode.BLOCKED.value,
                    reason="manual_reconciliation_required",
                    evidence_ref=current.check_ref,
                    requires_review=True,
                    disposition="requires_review",
                    receipt_state=current.state.value,
                )
            )
        return RecoveryResult(
            scope_id=scope_id,
            abandoned=abandoned,
            resolved=tuple(resolved),
            issues=tuple(issues),
        )
    finally:
        if created_journal and active_journal is not None:
            with contextlib.suppress(Exception):
                active_journal.close()
        if owns_lease and active_lease is not None:
            active_lease.release()
