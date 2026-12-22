"""Provider usage mapping, worst-case reservations and cache diagnostics for ticket 05.

All durable writes go through the ticket-04 journal: every network attempt
(success, retry, failed call, refused/truncated response and interrupted or
cancelled response) records a separate usage row with its own reservation.
Provider cache creation/read counters are read from the final assembled message
and stored disjointly; unknown interrupted usage is charged by the reserved
upper bound and marked estimated until reconciled.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Any

from ..contracts.errors import DeskAgentError, ErrorCode
from ..state.budget import (
    CACHE_WRITE_5M_USD_PER_MILLION,
    OUTPUT_USD_PER_MILLION,
    BudgetExceeded,
    Reservation,
    UpperBound,
    Usage,
    UsageConflictError,
    UsageRecord,
    UsageValidationError,
)
from ..state.receipts import Journal
from .prompt import MAX_INPUT_TOKENS, MODEL

__all__ = [
    "MAX_TOKENS_LOW",
    "MAX_TOKENS_MEDIUM",
    "CacheDiagnostic",
    "PlannerBudgetError",
    "UsageCounters",
    "cache_diagnostic",
    "counters_from_provider",
    "estimated_usage",
    "failed_usage",
    "known_usage",
    "normalize_provider_request_id",
    "record_attempt_usage",
    "upper_bound_for_max_tokens",
]

MAX_TOKENS_LOW = 1024
MAX_TOKENS_MEDIUM = 2048
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SECRET_PREFIXES = (
    "sk-",
    "sk_",
    "pk-",
    "ghp_",
    "gho_",
    "ghs_",
    "github_pat_",
    "akia",
    "asia",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "bearer",
    "basic",
    "-----begin",
)
_SECRET_MARKERS = (
    "password=",
    "secret=",
    "token=",
    "canary",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
)


class PlannerBudgetError(DeskAgentError):
    """A provider request exceeds the remaining ticket-04 task reservation."""

    code = ErrorCode.BUDGET


def _require_non_negative_int(value: object, *, label: str) -> int:
    if type(value) is not int or value < 0:
        raise UsageValidationError(f"{label} must be a non-negative integer")
    return value


@dataclass(frozen=True)
class UsageCounters:
    """Disjoint provider token counters for one request."""

    fresh: int
    cache_write_5m: int
    cache_read: int
    output: int

    def __post_init__(self) -> None:
        _require_non_negative_int(self.fresh, label="fresh")
        _require_non_negative_int(self.cache_write_5m, label="cache_write_5m")
        _require_non_negative_int(self.cache_read, label="cache_read")
        _require_non_negative_int(self.output, label="output")


@dataclass(frozen=True)
class CacheDiagnostic:
    """Recorded cache outcome from actual provider usage counters."""

    outcome: str
    hit: bool
    miss: bool
    cached_tokens: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "hit": self.hit,
            "miss": self.miss,
            "cached_tokens": self.cached_tokens,
        }


def _provider_field(source: Any, name: str) -> Any:
    if isinstance(source, Mapping):
        return source.get(name)
    return getattr(source, name, None)


def counters_from_provider(usage: Any) -> UsageCounters:
    """Read actual input/cache-creation/cache-read/output counters from SDK usage."""
    if usage is None:
        raise UsageValidationError("provider response has no usage object")
    fresh_raw = _provider_field(usage, "input_tokens")
    output_raw = _provider_field(usage, "output_tokens")
    write_raw = _provider_field(usage, "cache_creation_input_tokens")
    if write_raw is None:
        cache_creation = _provider_field(usage, "cache_creation")
        if cache_creation is not None:
            write_raw = _provider_field(cache_creation, "ephemeral_5m_input_tokens")
    read_raw = _provider_field(usage, "cache_read_input_tokens")
    if fresh_raw is None or output_raw is None:
        raise UsageValidationError("provider usage is missing required token counters")
    fresh = _require_non_negative_int(fresh_raw, label="input_tokens")
    output = _require_non_negative_int(output_raw, label="output_tokens")
    write = (
        0
        if write_raw is None
        else _require_non_negative_int(write_raw, label="cache_creation_input_tokens")
    )
    read = (
        0
        if read_raw is None
        else _require_non_negative_int(read_raw, label="cache_read_input_tokens")
    )
    return UsageCounters(
        fresh=fresh,
        cache_write_5m=write,
        cache_read=read,
        output=output,
    )


def cache_diagnostic(counters: UsageCounters) -> CacheDiagnostic:
    """Classify actual cache creation/hit counters and surface a diagnostic miss."""
    if counters.cache_read > 0:
        return CacheDiagnostic(
            outcome="hit",
            hit=True,
            miss=False,
            cached_tokens=counters.cache_read,
        )
    if counters.cache_write_5m > 0:
        return CacheDiagnostic(
            outcome="write",
            hit=False,
            miss=True,
            cached_tokens=counters.cache_write_5m,
        )
    return CacheDiagnostic(outcome="miss", hit=False, miss=True, cached_tokens=0)


def _ceil_micro_usd(amount: Decimal) -> int:
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def upper_bound_for_max_tokens(max_tokens: int) -> UpperBound:
    """Worst-case reservation bound for one request capped at the input cap.

    Cache writes (0.125 USD/Mtok) cost more than fresh input (0.10), so the
    upper bound treats all capped prompt tokens as five-minute cache writes plus
    the full output allowance. The 16,384 input cap stays below the 100k
    long-context threshold.
    """
    if type(max_tokens) is not int or max_tokens <= 0:
        raise UsageValidationError("max_tokens must be a positive integer")
    if max_tokens not in (MAX_TOKENS_LOW, MAX_TOKENS_MEDIUM):
        raise UsageValidationError("max_tokens must be 1024 (low) or 2048 (medium)")
    exact = (
        Decimal(MAX_INPUT_TOKENS) * CACHE_WRITE_5M_USD_PER_MILLION
        + Decimal(max_tokens) * OUTPUT_USD_PER_MILLION
    )
    return UpperBound(cost_micro_usd=_ceil_micro_usd(exact), requests=1)


def known_usage(
    *,
    run_id: str,
    request_id: str,
    effort: str,
    scope_id: str | None,
    counters: UsageCounters,
    model: str = MODEL,
) -> Usage:
    return Usage(
        run_id=run_id,
        request_id=request_id,
        model=model,
        effort=effort,
        fresh=counters.fresh,
        cache_write_5m=counters.cache_write_5m,
        cache_read=counters.cache_read,
        output=counters.output,
        estimated=False,
        scope_id=scope_id,
    )


def failed_usage(
    *,
    run_id: str,
    request_id: str,
    effort: str,
    scope_id: str | None,
    model: str = MODEL,
) -> Usage:
    """Known zero-token usage for a definitive failed call (counts one request)."""
    return Usage(
        run_id=run_id,
        request_id=request_id,
        model=model,
        effort=effort,
        fresh=0,
        cache_write_5m=0,
        cache_read=0,
        output=0,
        estimated=False,
        scope_id=scope_id,
    )


def estimated_usage(
    *,
    run_id: str,
    request_id: str,
    effort: str,
    scope_id: str | None,
    upper_bound_micro_usd: int,
    model: str = MODEL,
) -> Usage:
    """Unknown interrupted/partial usage charged at the reserved worst-case bound."""
    return Usage(
        run_id=run_id,
        request_id=request_id,
        model=model,
        effort=effort,
        fresh=None,
        cache_write_5m=None,
        cache_read=None,
        output=None,
        estimated=True,
        upper_bound_micro_usd=upper_bound_micro_usd,
        scope_id=scope_id,
    )


def normalize_provider_request_id(value: object) -> str | None:
    """Return a safe opaque provider request id, or None when absent/unsafe."""
    if not isinstance(value, str):
        return None
    if (
        _REQUEST_ID_RE.fullmatch(value) is None
        or ".." in value
        or "://" in value
        or len(value) > 128
    ):
        return None
    lowered = value.strip().lower()
    if any(lowered.startswith(prefix) for prefix in _SECRET_PREFIXES):
        return None
    if any(marker in lowered for marker in _SECRET_MARKERS):
        return None
    return value


def record_attempt_usage(
    journal: Journal,
    usage: Usage,
    *,
    reservation: Reservation | None = None,
) -> UsageRecord:
    """Persist one attempt usage row and release its reservation after success."""
    try:
        record = journal.record_usage(usage)
    except UsageConflictError:
        raise
    except BudgetExceeded as exc:  # pragma: no cover - reservations guard before send
        raise PlannerBudgetError("usage exceeded the task budget") from exc
    if reservation is not None:
        journal.budget.release(reservation)
    return record
