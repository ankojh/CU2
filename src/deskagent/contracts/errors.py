"""Error vocabulary and contract exceptions.

Error codes are stable wire values shared by results, journals and operator
reports. Only ``OK`` is a success code; every other code denotes a refusal,
an interruption or an uncertain outcome.

This module has no third-party imports and does not touch the display, model
providers or credentials.
"""

from __future__ import annotations

from enum import StrEnum

__all__ = [
    "ContractError",
    "ContractValidationError",
    "DepthExceededError",
    "DeskAgentError",
    "DuplicateKeyError",
    "ErrorCode",
    "InvalidJsonError",
    "InvalidProposalError",
    "MismatchError",
    "NonFiniteNumberError",
    "NullByteError",
    "PayloadTooLargeError",
    "StaleObservationError",
    "StopRequested",
    "StringTooLongError",
    "TaskNotVerifiableError",
    "UnavailableError",
    "UnknownVersionError",
]


class ErrorCode(StrEnum):
    """Closed error vocabulary for Result.code and runtime failures."""

    OK = "OK"
    INVALID = "INVALID"
    STALE = "STALE"
    AMBIGUOUS = "AMBIGUOUS"
    BLOCKED = "BLOCKED"
    UNAVAILABLE = "UNAVAILABLE"
    TIMEOUT = "TIMEOUT"
    INTERRUPTED = "INTERRUPTED"
    MISMATCH = "MISMATCH"
    UNCERTAIN = "UNCERTAIN"
    BUDGET = "BUDGET"
    REFUSAL = "REFUSAL"


class DeskAgentError(Exception):
    """Base class for local contract and runtime errors."""

    code: ErrorCode = ErrorCode.INVALID

    def __init__(self, message: str, *, code: ErrorCode | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


class ContractError(DeskAgentError):
    """A wire object, JSON payload or protocol step violated the contract."""

    code = ErrorCode.INVALID


class ContractValidationError(ContractError):
    """A parsed JSON value failed Pydantic or cross-field validation."""


class InvalidJsonError(ContractError):
    """The payload was not valid UTF-8 JSON."""


class DuplicateKeyError(ContractError):
    """A JSON object contained the same member name more than once."""


class NonFiniteNumberError(ContractError):
    """A payload used NaN, Infinity or a number that overflowed to infinity."""


class NullByteError(ContractError):
    """A string or key contained a NUL character."""


class StringTooLongError(ContractError):
    """An individual string exceeded 4096 UTF-8 bytes."""


class DepthExceededError(ContractError):
    """A payload nested containers deeper than 12 levels."""


class PayloadTooLargeError(ContractError):
    """A serialized payload exceeded 64 KiB (65536 UTF-8 bytes)."""


class UnknownVersionError(ContractError):
    """A wire object carried a version other than integer 1."""


class InvalidProposalError(ContractError):
    """A proposal failed Pydantic or cross-field validation."""


class StaleObservationError(ContractError):
    """A proposal referenced an observation handle other than the current one."""

    code = ErrorCode.STALE


class MismatchError(ContractError):
    """Task, observation or scope identities did not agree."""

    code = ErrorCode.MISMATCH


class TaskNotVerifiableError(ContractError):
    """A write was proposed for a task with no trusted outcome checks."""

    code = ErrorCode.REFUSAL


class StopRequested(ContractError):
    """The stop token rejected an epoch or the stop latch is asserted."""

    code = ErrorCode.INTERRUPTED


class UnavailableError(ContractError):
    """A fake or port was asked for work it has no scripted answer for."""

    code = ErrorCode.UNAVAILABLE
