"""Ticket 11 unified cancellable controller, executor, verification and recovery."""

from __future__ import annotations

from .controller import (
    CompositeRegistry,
    RunReport,
    RuntimePorts,
    TerminalStatus,
    run,
)
from .executor import (
    BudgetGuard,
    DispatchOutcome,
    ExecutionTemplate,
    Executor,
    Receipt,
    execute_one,
)
from .lease import (
    SessionLease,
    SessionLeaseError,
    SessionLockedError,
    SessionLockError,
    acquire_session_lock,
    default_lock_path,
)
from .recover import Issue, RecoveryResult, recover, recover_with_report
from .verify import (
    BoundedEventBus,
    VerificationEvent,
    VerificationResult,
    verify_checks,
)

__all__ = [
    "BoundedEventBus",
    "BudgetGuard",
    "CompositeRegistry",
    "DispatchOutcome",
    "ExecutionTemplate",
    "Executor",
    "Issue",
    "Receipt",
    "RecoveryResult",
    "RunReport",
    "RuntimePorts",
    "SessionLease",
    "SessionLeaseError",
    "SessionLockError",
    "SessionLockedError",
    "TerminalStatus",
    "VerificationEvent",
    "VerificationResult",
    "acquire_session_lock",
    "default_lock_path",
    "execute_one",
    "recover",
    "recover_with_report",
    "run",
    "verify_checks",
]
