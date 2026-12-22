"""Exact Decimal billing, usage normalization and task budget reservations.

Haiku 5.5 standard rates (USD per million tokens, source:
https://platform.claude.com/docs/en/models/haiku-5-5/overview):

* fresh input          0.10
* five-minute cache write 0.125
* cache hit            0.01
* output               0.50

For a total prompt of at most 100,000 tokens those rates apply directly.
Above 100,000 total prompt tokens a fivefold multiplier applies to all four
rates and the request is flagged as an invariant failure. Provider counters
are disjoint: ``total_prompt = fresh + cache_write_5m + cache_read`` and
cached tokens are never counted twice.

Amounts are computed with :class:`decimal.Decimal` in microdollars (token
count times USD-per-million is already microdollars per token) and rounded
once per request to an integer with ``ROUND_HALF_UP``.

The default per-task caps are $0.25 (250,000 microdollars), 60 provider
requests, 150 primitives and 180 seconds of active time. ``reserve`` refuses a
request whose upper bound would exceed any remaining cap. Unknown token
counters reserve the worst-case remaining budget and stay reported separately
as estimated until reconciled.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from ..contracts.errors import DeskAgentError, ErrorCode
from ..contracts.types import new_uuid4

__all__ = [
    "CACHE_READ_USD_PER_MILLION",
    "CACHE_WRITE_5M_USD_PER_MILLION",
    "DEFAULT_MAX_ACTIVE_NS",
    "DEFAULT_MAX_PRIMITIVES",
    "DEFAULT_MAX_PROVIDER_REQUESTS",
    "DEFAULT_TASK_CAP_MICRO_USD",
    "FRESH_INPUT_USD_PER_MILLION",
    "LONG_CONTEXT_RATE_REV",
    "LONG_PROMPT_MULTIPLIER",
    "LONG_PROMPT_THRESHOLD_TOKENS",
    "OUTPUT_USD_PER_MILLION",
    "RATE_REV",
    "RATE_SOURCE_URL",
    "Budget",
    "BudgetCaps",
    "BudgetError",
    "BudgetExceeded",
    "BudgetInvariantError",
    "BudgetSnapshot",
    "BudgetTracker",
    "CostBreakdown",
    "Reservation",
    "UpperBound",
    "Usage",
    "UsageConflictError",
    "UsageRecord",
    "UsageValidationError",
    "compute_cost",
    "explicit_usage_bound",
    "normalize_usage",
    "rates_for_prompt",
]


class BudgetError(DeskAgentError):
    """Base error for budget accounting and reservation failures."""

    code = ErrorCode.BUDGET


class BudgetExceeded(BudgetError):
    """A request upper bound exceeds the remaining task reservation."""


class BudgetInvariantError(BudgetError):
    """A budget invariant was violated (recorded and reported)."""


class UsageValidationError(DeskAgentError):
    """Usage input contained invalid counters, identifiers or flags."""

    code = ErrorCode.INVALID


class UsageConflictError(DeskAgentError):
    """A duplicate usage request id carried conflicting values."""

    code = ErrorCode.INVALID


RATE_REV = "haiku-5-5-standard-2026-12"
LONG_CONTEXT_RATE_REV = RATE_REV + "+long-context-5x"
RATE_SOURCE_URL = "https://platform.claude.com/docs/en/models/haiku-5-5/overview"

FRESH_INPUT_USD_PER_MILLION = Decimal("0.10")
CACHE_WRITE_5M_USD_PER_MILLION = Decimal("0.125")
CACHE_READ_USD_PER_MILLION = Decimal("0.01")
OUTPUT_USD_PER_MILLION = Decimal("0.50")
LONG_PROMPT_THRESHOLD_TOKENS = 100_000
LONG_PROMPT_MULTIPLIER = Decimal("5")
_ONE = Decimal("1")

DEFAULT_TASK_CAP_MICRO_USD = 250_000
DEFAULT_MAX_PROVIDER_REQUESTS = 60
DEFAULT_MAX_PRIMITIVES = 150
DEFAULT_MAX_ACTIVE_NS = 180_000_000_000

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_RATE_REV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:+-]{0,63}$")


def _require_int(value: object, *, label: str, minimum: int = 0) -> int:
    if type(value) is not int:
        raise UsageValidationError(f"{label} must be an integer")
    if value < minimum:
        raise UsageValidationError(f"{label} must be at least {minimum}")
    return value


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


def _require_identifier(value: object, *, label: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER_RE.fullmatch(value) is None:
        raise UsageValidationError(f"{label} must be an opaque identifier")
    if ".." in value or "://" in value:
        raise UsageValidationError(f"{label} must not contain paths or URLs")
    lowered = value.strip().lower()
    if any(lowered.startswith(prefix) for prefix in _SECRET_PREFIXES) or any(
        marker in lowered for marker in _SECRET_MARKERS
    ):
        raise UsageValidationError(f"{label} must not contain secret-like material")
    return value


@dataclass(frozen=True)
class CostBreakdown:
    """Exact cost calculation for one provider request."""

    fresh: int
    cache_write_5m: int
    cache_read: int
    output: int
    total_prompt_tokens: int
    multiplier: int
    cost_micro_usd: int
    rate_rev: str
    invariant_failure: bool


def rates_for_prompt(total_prompt_tokens: int) -> tuple[dict[str, Decimal], int, bool]:
    """Return applied per-million rates, multiplier and invariant flag."""
    if type(total_prompt_tokens) is not int or total_prompt_tokens < 0:
        raise UsageValidationError("total prompt tokens must be a non-negative integer")
    multiplier = 5 if total_prompt_tokens > LONG_PROMPT_THRESHOLD_TOKENS else 1
    factor = Decimal(multiplier)
    rates = {
        "fresh": FRESH_INPUT_USD_PER_MILLION * factor,
        "cache_write_5m": CACHE_WRITE_5M_USD_PER_MILLION * factor,
        "cache_read": CACHE_READ_USD_PER_MILLION * factor,
        "output": OUTPUT_USD_PER_MILLION * factor,
    }
    return rates, multiplier, multiplier > 1


def compute_cost(fresh: int, cache_write_5m: int, cache_read: int, output: int) -> CostBreakdown:
    """Compute one request's microdollar cost with a single Decimal rounding."""
    fresh_i = _require_int(fresh, label="fresh")
    write_i = _require_int(cache_write_5m, label="cache_write_5m")
    read_i = _require_int(cache_read, label="cache_read")
    output_i = _require_int(output, label="output")
    total_prompt = fresh_i + write_i + read_i
    rates, multiplier, invariant = rates_for_prompt(total_prompt)
    # token_count * USD_per_million == microdollars (10^-6 USD).
    exact = (
        Decimal(fresh_i) * rates["fresh"]
        + Decimal(write_i) * rates["cache_write_5m"]
        + Decimal(read_i) * rates["cache_read"]
        + Decimal(output_i) * rates["output"]
    )
    micro = int(exact.quantize(_ONE, rounding=ROUND_HALF_UP))
    return CostBreakdown(
        fresh=fresh_i,
        cache_write_5m=write_i,
        cache_read=read_i,
        output=output_i,
        total_prompt_tokens=total_prompt,
        multiplier=multiplier,
        cost_micro_usd=micro,
        rate_rev=LONG_CONTEXT_RATE_REV if invariant else RATE_REV,
        invariant_failure=invariant,
    )


@dataclass(frozen=True)
class Usage:
    """Caller-supplied usage for one provider request.

    ``None`` token counters denote unknown provider usage. Such a record is
    stored as ``estimated=True`` and reserves the worst-case cost until
    reconciled with :meth:`Journal.reconcile_usage`.
    """

    run_id: str
    request_id: str
    model: str
    effort: str
    fresh: int | None = None
    cache_write_5m: int | None = None
    cache_read: int | None = None
    output: int | None = None
    estimated: bool | None = None
    upper_bound_micro_usd: int | None = None
    cost_micro_usd: int | None = None
    rate_rev: str | None = None
    scope_id: str | None = None


@dataclass(frozen=True)
class UsageRecord:
    """Normalized usage row persisted in the journal."""

    run_id: str
    request_id: str
    model: str
    effort: str
    fresh: int | None
    cache_write_5m: int | None
    cache_read: int | None
    output: int | None
    cost_micro_usd: int
    rate_rev: str
    estimated: bool

    @property
    def invariant_failure(self) -> bool:
        return self.rate_rev.endswith("+long-context-5x")

    @property
    def known_tokens(self) -> bool:
        return all(
            value is not None
            for value in (self.fresh, self.cache_write_5m, self.cache_read, self.output)
        )


def explicit_usage_bound(usage: Usage | UsageRecord | Mapping[str, Any]) -> int | None:
    """Return an explicit unknown-usage upper bound, or None if derived from budget."""
    if isinstance(usage, UsageRecord):
        return None
    raw: Mapping[str, Any]
    if isinstance(usage, Usage):
        raw = {
            "upper_bound_micro_usd": usage.upper_bound_micro_usd,
            "cost_micro_usd": usage.cost_micro_usd,
        }
    elif isinstance(usage, Mapping):
        raw = usage
    else:
        raise UsageValidationError("usage must be Usage, UsageRecord or mapping")
    upper_raw = raw.get("upper_bound_micro_usd")
    cost_raw = raw.get("cost_micro_usd")
    upper = None if upper_raw is None else _require_int(upper_raw, label="upper_bound_micro_usd")
    cost = None if cost_raw is None else _require_int(cost_raw, label="cost_micro_usd")
    if upper is not None and cost is not None and upper != cost:
        raise UsageValidationError("upper_bound_micro_usd and cost_micro_usd disagree")
    return upper if upper is not None else cost


def normalize_usage(
    usage: Usage | UsageRecord | Mapping[str, Any],
    *,
    remaining_micro_usd: int | None,
) -> tuple[UsageRecord, CostBreakdown | None]:
    """Validate usage and compute exact or worst-case cost without storage."""
    if isinstance(usage, UsageRecord):
        fresh = None if usage.fresh is None else _require_int(usage.fresh, label="fresh")
        write = (
            None
            if usage.cache_write_5m is None
            else _require_int(usage.cache_write_5m, label="cache_write_5m")
        )
        read = (
            None if usage.cache_read is None else _require_int(usage.cache_read, label="cache_read")
        )
        out = None if usage.output is None else _require_int(usage.output, label="output")
        cost = _require_int(usage.cost_micro_usd, label="cost_micro_usd")
        record = UsageRecord(
            run_id=_require_identifier(usage.run_id, label="run_id"),
            request_id=_require_identifier(usage.request_id, label="request_id"),
            model=_require_identifier(usage.model, label="model"),
            effort=_require_identifier(usage.effort, label="effort"),
            fresh=fresh,
            cache_write_5m=write,
            cache_read=read,
            output=out,
            cost_micro_usd=cost,
            rate_rev=_validate_rate_rev(usage.rate_rev),
            estimated=bool(usage.estimated),
        )
        return record, None

    raw: Mapping[str, Any]
    if isinstance(usage, Usage):
        raw = {
            "run_id": usage.run_id,
            "request_id": usage.request_id,
            "model": usage.model,
            "effort": usage.effort,
            "fresh": usage.fresh,
            "cache_write_5m": usage.cache_write_5m,
            "cache_read": usage.cache_read,
            "output": usage.output,
            "estimated": usage.estimated,
            "upper_bound_micro_usd": usage.upper_bound_micro_usd,
            "cost_micro_usd": usage.cost_micro_usd,
            "rate_rev": usage.rate_rev,
            "scope_id": usage.scope_id,
        }
    elif isinstance(usage, Mapping):
        raw = usage
    else:
        raise UsageValidationError("usage must be Usage, UsageRecord or mapping")

    allowed = {
        "run_id",
        "request_id",
        "model",
        "effort",
        "fresh",
        "cache_write_5m",
        "cache_read",
        "output",
        "estimated",
        "upper_bound_micro_usd",
        "cost_micro_usd",
        "rate_rev",
        "scope_id",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise UsageValidationError(
            "usage contains unsupported fields: " + ", ".join(sorted(str(k) for k in unknown))
        )
    run_id = _require_identifier(raw.get("run_id"), label="run_id")
    request_id = _require_identifier(raw.get("request_id"), label="request_id")
    model = _require_identifier(raw.get("model"), label="model")
    effort = _require_identifier(raw.get("effort"), label="effort")
    scope_id_raw = raw.get("scope_id")
    if scope_id_raw is not None:
        _require_identifier(scope_id_raw, label="scope_id")

    token_values: dict[str, int | None] = {}
    for name in ("fresh", "cache_write_5m", "cache_read", "output"):
        value = raw.get(name)
        token_values[name] = None if value is None else _require_int(value, label=name)

    estimated_raw = raw.get("estimated")
    if estimated_raw is not None and type(estimated_raw) is not bool:
        raise UsageValidationError("estimated flag must be a boolean or null")
    estimated_flag: bool | None = estimated_raw
    upper_raw = raw.get("upper_bound_micro_usd")
    upper_bound = (
        None if upper_raw is None else _require_int(upper_raw, label="upper_bound_micro_usd")
    )
    supplied_cost_raw = raw.get("cost_micro_usd")
    supplied_cost = (
        None
        if supplied_cost_raw is None
        else _require_int(supplied_cost_raw, label="cost_micro_usd")
    )
    rate_rev_raw = raw.get("rate_rev")
    supplied_rate_rev = None if rate_rev_raw is None else _validate_rate_rev(rate_rev_raw)

    fresh_v = token_values["fresh"]
    write_v = token_values["cache_write_5m"]
    read_v = token_values["cache_read"]
    output_v = token_values["output"]
    all_known = (
        fresh_v is not None and write_v is not None and read_v is not None and output_v is not None
    )
    if all_known:
        assert fresh_v is not None
        assert write_v is not None
        assert read_v is not None
        assert output_v is not None
        breakdown = compute_cost(fresh_v, write_v, read_v, output_v)
        if supplied_cost is not None and supplied_cost != breakdown.cost_micro_usd:
            raise UsageValidationError(
                "supplied cost_micro_usd does not match exact Decimal billing"
            )
        estimated = bool(estimated_flag) if estimated_flag is not None else False
        record = UsageRecord(
            run_id=run_id,
            request_id=request_id,
            model=model,
            effort=effort,
            fresh=fresh_v,
            cache_write_5m=write_v,
            cache_read=read_v,
            output=output_v,
            cost_micro_usd=breakdown.cost_micro_usd,
            rate_rev=supplied_rate_rev or breakdown.rate_rev,
            estimated=estimated,
        )
        return record, breakdown

    if estimated_flag is False:
        raise UsageValidationError("unknown token counters cannot be marked non-estimated")
    # Unknown usage reserves the worst case: an explicit upper bound or the
    # currently unreserved task budget.
    if upper_bound is not None and supplied_cost is not None and upper_bound != supplied_cost:
        raise UsageValidationError("upper_bound_micro_usd and cost_micro_usd disagree")
    explicit_bound = upper_bound if upper_bound is not None else supplied_cost
    if explicit_bound is not None:
        worst_case = explicit_bound
    elif remaining_micro_usd is not None:
        worst_case = max(0, remaining_micro_usd)
    else:
        worst_case = DEFAULT_TASK_CAP_MICRO_USD
    record = UsageRecord(
        run_id=run_id,
        request_id=request_id,
        model=model,
        effort=effort,
        fresh=fresh_v,
        cache_write_5m=write_v,
        cache_read=read_v,
        output=output_v,
        cost_micro_usd=worst_case,
        rate_rev=supplied_rate_rev or RATE_REV,
        estimated=True,
    )
    return record, None


def _validate_rate_rev(value: str) -> str:
    if not isinstance(value, str) or _RATE_REV_RE.fullmatch(value) is None:
        raise UsageValidationError("rate_rev must be a short rate identifier")
    return value


@dataclass(frozen=True)
class BudgetCaps:
    """Per-task hard caps; defaults match the ticket-04 contract."""

    max_cost_micro_usd: int = DEFAULT_TASK_CAP_MICRO_USD
    max_requests: int = DEFAULT_MAX_PROVIDER_REQUESTS
    max_primitives: int = DEFAULT_MAX_PRIMITIVES
    max_active_ns: int = DEFAULT_MAX_ACTIVE_NS

    def __post_init__(self) -> None:
        for name in (
            "max_cost_micro_usd",
            "max_requests",
            "max_primitives",
            "max_active_ns",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise BudgetError(f"{name} must be a non-negative integer")


@dataclass(frozen=True)
class UpperBound:
    """Upper bound for one reservation request."""

    cost_micro_usd: int
    requests: int = 1
    primitives: int = 0
    active_ns: int = 0

    def __post_init__(self) -> None:
        for name in ("cost_micro_usd", "requests", "primitives", "active_ns"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise BudgetError(f"{name} must be a non-negative integer")


@dataclass(frozen=True)
class Reservation:
    """An active in-memory budget reservation against one run/task."""

    reservation_id: str
    run_id: str
    cost_micro_usd: int
    requests: int
    primitives: int
    active_ns: int
    request_id: str | None = None
    created_ns: int = 0


@dataclass(frozen=True)
class BudgetSnapshot:
    """Point-in-time budget accounting with estimated spend kept separate."""

    run_id: str
    caps: BudgetCaps
    confirmed_micro_usd: int
    estimated_micro_usd: int
    reserved_micro_usd: int
    remaining_micro_usd: int
    requests_used: int
    requests_reserved: int
    requests_remaining: int
    primitives_used: int
    primitives_reserved: int
    primitives_remaining: int
    active_ns_used: int
    active_ns_reserved: int
    active_ns_remaining: int
    invariant_failures: tuple[str, ...]

    @property
    def spent_micro_usd(self) -> int:
        return self.confirmed_micro_usd + self.estimated_micro_usd

    @property
    def total_cost_micro_usd(self) -> int:
        return self.confirmed_micro_usd + self.estimated_micro_usd


@dataclass
class _RunLedger:
    confirmed_micro_usd: int = 0
    estimated_micro_usd: int = 0
    reserved_micro_usd: int = 0
    requests_used: int = 0
    requests_reserved: int = 0
    primitives_used: int = 0
    primitives_reserved: int = 0
    active_ns_used: int = 0
    active_ns_reserved: int = 0
    reservations: dict[str, Reservation] = field(default_factory=dict)
    invariant_failures: list[str] = field(default_factory=list)


def _coerce_upper_bound(
    upper_bound: int | UpperBound | Mapping[str, Any],
    *,
    requests: int | None,
    primitives: int | None,
    active_ns: int | None,
) -> UpperBound:
    if isinstance(upper_bound, UpperBound):
        bound = upper_bound
    elif type(upper_bound) is int:
        bound = UpperBound(cost_micro_usd=upper_bound)
    elif isinstance(upper_bound, Mapping):
        allowed = {"cost_micro_usd", "requests", "primitives", "active_ns"}
        unknown = set(upper_bound) - allowed
        if unknown:
            raise BudgetError("upper bound mapping contains unsupported fields")
        cost = _require_int(upper_bound.get("cost_micro_usd"), label="cost_micro_usd")
        req = upper_bound.get("requests", 1)
        prim = upper_bound.get("primitives", 0)
        active = upper_bound.get("active_ns", 0)
        if type(req) is not int or type(prim) is not int or type(active) is not int:
            raise BudgetError("upper bound counters must be integers")
        bound = UpperBound(cost_micro_usd=cost, requests=req, primitives=prim, active_ns=active)
    else:
        raise BudgetError("upper bound must be int, UpperBound or mapping")
    if requests is not None:
        bound = replace(bound, requests=_require_int(requests, label="requests"))
    if primitives is not None:
        bound = replace(bound, primitives=_require_int(primitives, label="primitives"))
    if active_ns is not None:
        bound = replace(bound, active_ns=_require_int(active_ns, label="active_ns"))
    return bound


class BudgetTracker:
    """In-memory per-run budget reservations and measured-spend accounting."""

    def __init__(
        self,
        caps: BudgetCaps | None = None,
        *,
        mono_ns: Any = None,
    ) -> None:
        self.caps = caps or BudgetCaps()
        self._mono_ns = mono_ns if callable(mono_ns) else (lambda: 0)
        self._lock = threading.RLock()
        self._runs: dict[str, _RunLedger] = {}

    def _ledger(self, run_id: str) -> _RunLedger:
        run = _require_identifier(run_id, label="run_id")
        ledger = self._runs.get(run)
        if ledger is None:
            ledger = _RunLedger()
            self._runs[run] = ledger
        return ledger

    def _snapshot(self, run_id: str, ledger: _RunLedger) -> BudgetSnapshot:
        caps = self.caps
        committed = ledger.confirmed_micro_usd + ledger.estimated_micro_usd
        remaining_cost = max(0, caps.max_cost_micro_usd - committed - ledger.reserved_micro_usd)
        requests_remaining = max(
            0, caps.max_requests - ledger.requests_used - ledger.requests_reserved
        )
        primitives_remaining = max(
            0, caps.max_primitives - ledger.primitives_used - ledger.primitives_reserved
        )
        active_remaining = max(
            0, caps.max_active_ns - ledger.active_ns_used - ledger.active_ns_reserved
        )
        return BudgetSnapshot(
            run_id=run_id,
            caps=caps,
            confirmed_micro_usd=ledger.confirmed_micro_usd,
            estimated_micro_usd=ledger.estimated_micro_usd,
            reserved_micro_usd=ledger.reserved_micro_usd,
            remaining_micro_usd=remaining_cost,
            requests_used=ledger.requests_used,
            requests_reserved=ledger.requests_reserved,
            requests_remaining=requests_remaining,
            primitives_used=ledger.primitives_used,
            primitives_reserved=ledger.primitives_reserved,
            primitives_remaining=primitives_remaining,
            active_ns_used=ledger.active_ns_used,
            active_ns_reserved=ledger.active_ns_reserved,
            active_ns_remaining=active_remaining,
            invariant_failures=tuple(ledger.invariant_failures),
        )

    def snapshot(self, run_id: str) -> BudgetSnapshot:
        with self._lock:
            return self._snapshot(run_id, self._ledger(run_id))

    def remaining(self, run_id: str) -> int:
        return self.snapshot(run_id).remaining_micro_usd

    def worst_case_remaining(self, run_id: str) -> int:
        """Return currently unreserved remaining task budget."""
        return self.remaining(run_id)

    def worst_case_budget(self, run_id: str, request_id: str | None = None) -> int:
        """Worst-case microdollar bound for an unknown-usage report.

        A reservation matching ``request_id`` (or the sole unlabelled active
        reservation) determines the bound for that request. With no active
        reservation the currently unreserved remaining budget is used; with
        several unmatched reservations the largest active bound or remaining
        budget is used so unknown usage can never be recorded as zero merely
        because a reservation consumed the remaining cap.
        """
        with self._lock:
            ledger = self._ledger(run_id)
            snapshot = self._snapshot(run_id, ledger)
            active = list(ledger.reservations.values())
            if not active:
                return snapshot.remaining_micro_usd
            if request_id is not None:
                for reservation in active:
                    if reservation.request_id == request_id:
                        return reservation.cost_micro_usd
            if len(active) == 1 and active[0].request_id is None:
                return active[0].cost_micro_usd
            return max(
                snapshot.remaining_micro_usd,
                max(reservation.cost_micro_usd for reservation in active),
            )

    def reserve(
        self,
        run_id: str,
        upper_bound: int | UpperBound | Mapping[str, Any],
        *,
        requests: int | None = None,
        primitives: int | None = None,
        active_ns: int | None = None,
        request_id: str | None = None,
    ) -> Reservation:
        bound = _coerce_upper_bound(
            upper_bound, requests=requests, primitives=primitives, active_ns=active_ns
        )
        with self._lock:
            ledger = self._ledger(run_id)
            run = _require_identifier(run_id, label="run_id")
            if request_id is not None:
                _require_identifier(request_id, label="request_id")
                for existing in ledger.reservations.values():
                    if existing.request_id == request_id:
                        if (
                            existing.cost_micro_usd == bound.cost_micro_usd
                            and existing.requests == bound.requests
                            and existing.primitives == bound.primitives
                            and existing.active_ns == bound.active_ns
                        ):
                            return existing
                        raise BudgetError("conflicting active reservation for request_id")
            caps = self.caps
            remaining_cost = caps.max_cost_micro_usd - (
                ledger.confirmed_micro_usd + ledger.estimated_micro_usd + ledger.reserved_micro_usd
            )
            if bound.cost_micro_usd > remaining_cost:
                raise BudgetExceeded(
                    "request upper bound exceeds remaining cost reservation "
                    f"({bound.cost_micro_usd} > {max(0, remaining_cost)} microdollars)"
                )
            remaining_requests = caps.max_requests - (
                ledger.requests_used + ledger.requests_reserved
            )
            if bound.requests > remaining_requests:
                raise BudgetExceeded(
                    f"request exceeds remaining provider request budget "
                    f"({bound.requests} > {max(0, remaining_requests)})"
                )
            remaining_primitives = caps.max_primitives - (
                ledger.primitives_used + ledger.primitives_reserved
            )
            if bound.primitives > remaining_primitives:
                raise BudgetExceeded(
                    f"request exceeds remaining primitive budget "
                    f"({bound.primitives} > {max(0, remaining_primitives)})"
                )
            remaining_active = caps.max_active_ns - (
                ledger.active_ns_used + ledger.active_ns_reserved
            )
            if bound.active_ns > remaining_active:
                raise BudgetExceeded(
                    f"request exceeds remaining active-time budget "
                    f"({bound.active_ns} > {max(0, remaining_active)} ns)"
                )
            reservation = Reservation(
                reservation_id=new_uuid4(),
                run_id=run,
                cost_micro_usd=bound.cost_micro_usd,
                requests=bound.requests,
                primitives=bound.primitives,
                active_ns=bound.active_ns,
                request_id=request_id,
                created_ns=int(self._mono_ns()),
            )
            ledger.reservations[reservation.reservation_id] = reservation
            ledger.reserved_micro_usd += reservation.cost_micro_usd
            ledger.requests_reserved += reservation.requests
            ledger.primitives_reserved += reservation.primitives
            ledger.active_ns_reserved += reservation.active_ns
            return reservation

    def release(self, reservation: Reservation | str, *, run_id: str | None = None) -> bool:
        with self._lock:
            key = reservation if isinstance(reservation, str) else reservation.reservation_id
            if run_id is not None:
                candidates = [run_id]
            elif isinstance(reservation, Reservation):
                candidates = [reservation.run_id]
            else:
                candidates = list(self._runs)
            for run in candidates:
                ledger = self._runs.get(run)
                if ledger is None or key not in ledger.reservations:
                    continue
                record = ledger.reservations.pop(key)
                ledger.reserved_micro_usd -= record.cost_micro_usd
                ledger.requests_reserved -= record.requests
                ledger.primitives_reserved -= record.primitives
                ledger.active_ns_reserved -= record.active_ns
                return True
            return False

    def _flag_caps(self, ledger: _RunLedger) -> None:
        caps = self.caps
        checks = (
            (
                "cost_cap_exceeded",
                ledger.confirmed_micro_usd + ledger.estimated_micro_usd > caps.max_cost_micro_usd,
            ),
            ("requests_cap_exceeded", ledger.requests_used > caps.max_requests),
            ("primitives_cap_exceeded", ledger.primitives_used > caps.max_primitives),
            ("active_time_cap_exceeded", ledger.active_ns_used > caps.max_active_ns),
        )
        for label, failed in checks:
            if failed and label not in ledger.invariant_failures:
                ledger.invariant_failures.append(label)

    def commit_usage(
        self,
        run_id: str,
        request_id: str,
        cost_micro_usd: int,
        *,
        estimated: bool = False,
        requests: int = 1,
        primitives: int = 0,
        active_ns: int = 0,
        reservation_id: str | None = None,
    ) -> BudgetSnapshot:
        cost = _require_int(cost_micro_usd, label="cost_micro_usd")
        with self._lock:
            ledger = self._ledger(run_id)
            _require_identifier(request_id, label="request_id")
            reserved_record: Reservation | None = None
            if reservation_id is not None:
                reserved_record = ledger.reservations.get(reservation_id)
            else:
                for candidate in ledger.reservations.values():
                    if candidate.request_id == request_id:
                        reserved_record = candidate
                        break
                if reserved_record is None:
                    active = list(ledger.reservations.values())
                    if len(active) == 1 and active[0].request_id is None:
                        reserved_record = active[0]
            if reserved_record is not None:
                self.release(reserved_record, run_id=run_id)
            if estimated:
                ledger.estimated_micro_usd += cost
            else:
                ledger.confirmed_micro_usd += cost
            ledger.requests_used += requests
            ledger.primitives_used += primitives
            ledger.active_ns_used += active_ns
            self._flag_caps(ledger)
            return self._snapshot(run_id, ledger)

    def reconcile_estimated(
        self,
        run_id: str,
        request_id: str,
        old_cost_micro_usd: int,
        new_cost_micro_usd: int,
    ) -> BudgetSnapshot:
        old = _require_int(old_cost_micro_usd, label="old_cost_micro_usd")
        new = _require_int(new_cost_micro_usd, label="new_cost_micro_usd")
        with self._lock:
            ledger = self._ledger(run_id)
            _require_identifier(request_id, label="request_id")
            ledger.estimated_micro_usd = max(0, ledger.estimated_micro_usd - old)
            ledger.confirmed_micro_usd += new
            self._flag_caps(ledger)
            return self._snapshot(run_id, ledger)

    def restore_usage(
        self,
        run_id: str,
        request_id: str,
        cost_micro_usd: int,
        *,
        estimated: bool = False,
    ) -> BudgetSnapshot:
        """Restore persisted usage totals when a journal is reopened."""
        return self.commit_usage(
            run_id,
            request_id,
            cost_micro_usd,
            estimated=estimated,
            requests=1,
        )

    def record_activity(
        self,
        run_id: str,
        *,
        primitives: int = 0,
        active_ns: int = 0,
    ) -> BudgetSnapshot:
        prim = _require_int(primitives, label="primitives")
        active = _require_int(active_ns, label="active_ns")
        with self._lock:
            ledger = self._ledger(run_id)
            caps = self.caps
            if ledger.primitives_used + ledger.primitives_reserved + prim > caps.max_primitives:
                raise BudgetExceeded("activity exceeds remaining primitive budget")
            if ledger.active_ns_used + ledger.active_ns_reserved + active > caps.max_active_ns:
                raise BudgetExceeded("activity exceeds remaining active-time budget")
            ledger.primitives_used += prim
            ledger.active_ns_used += active
            self._flag_caps(ledger)
            return self._snapshot(run_id, ledger)


# Friendly short alias used by callers that think in terms of the thread budget.
Budget = BudgetTracker
