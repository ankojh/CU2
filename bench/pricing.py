"""Pinned Haiku 5.5 pricing, exact usage billing and durable spend caps.

No provider call is made here.  Rates use the same documented standard Haiku
5.5 schedule as ticket 04/05 (USD per million tokens, 2026-12 revision):

* fresh input 0.10, five-minute cache write 0.125, cache read 0.01, output 0.50
* prompts above 100,000 total tokens use the documented 5x long-context rate
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

__all__ = [
    "GEMINI_LIVE_AUDIO_TOKENS_PER_SECOND",
    "GEMINI_LIVE_INPUT_USD_PER_MILLION",
    "GEMINI_LIVE_MODEL",
    "GEMINI_LIVE_OUTPUT_USD_PER_MILLION",
    "GEMINI_LIVE_SOURCE",
    "OPENAI_REALTIME_TRANSCRIBE_MODEL",
    "OPENAI_REALTIME_TRANSCRIBE_SOURCE",
    "OPENAI_REALTIME_TRANSCRIBE_USD_PER_MINUTE",
    "PRICING_DATE",
    "PRICING_MODEL",
    "PRICING_SOURCE",
    "SPEECH_PRICING_DATE",
    "BillingReconciliation",
    "CostEstimate",
    "Pricing",
    "SpendCap",
    "SpendCapExceeded",
    "compute_cost",
    "compute_cost_micro_usd",
    "compute_speech_cost_micro_usd",
    "load_pricing",
    "reconcile_bills",
    "speech_worst_case_reservation_micro_usd",
    "usd_per_active_hour",
    "usd_per_verified_success",
]

PRICING_MODEL = "claude-haiku-5-5"
PRICING_DATE = "2026-12-22"
PRICING_SOURCE = "https://platform.claude.com/docs/en/models/haiku-5-5/overview"
RATE_REV = "haiku-5-5-standard-2026-12"
LONG_PROMPT_THRESHOLD_TOKENS = 100_000
LONG_PROMPT_MULTIPLIER = Decimal("5")
_ONE = Decimal("1")


@dataclass(frozen=True)
class Pricing:
    model_id: str
    as_of: str
    fresh_input_usd_per_million: Decimal
    cache_write_5m_usd_per_million: Decimal
    cache_read_usd_per_million: Decimal
    output_usd_per_million: Decimal
    source: str = PRICING_SOURCE
    rate_rev: str = RATE_REV

    def __post_init__(self) -> None:
        for name in (
            "fresh_input_usd_per_million",
            "cache_write_5m_usd_per_million",
            "cache_read_usd_per_million",
            "output_usd_per_million",
        ):
            value = getattr(self, name)
            if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
                raise ValueError(f"{name} must be a finite non-negative Decimal")
        if not isinstance(self.model_id, str) or not self.model_id:
            raise ValueError("pricing model_id is required")
        if not isinstance(self.as_of, str) or not self.as_of:
            raise ValueError("pricing as_of date is required")

    @property
    def rate_micro_usd(self) -> dict[str, Decimal]:
        # token_count * USD_per_million == microdollars.
        return {
            "fresh": self.fresh_input_usd_per_million,
            "cache_write_5m": self.cache_write_5m_usd_per_million,
            "cache_read": self.cache_read_usd_per_million,
            "output": self.output_usd_per_million,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "as_of": self.as_of,
            "currency": "USD",
            "unit": "USD_per_million_tokens",
            "fresh_input": float(self.fresh_input_usd_per_million),
            "cache_write_5m": float(self.cache_write_5m_usd_per_million),
            "cache_read": float(self.cache_read_usd_per_million),
            "output": float(self.output_usd_per_million),
            "rate_rev": self.rate_rev,
            "source": self.source,
        }


DEFAULT_PRICING = Pricing(
    model_id=PRICING_MODEL,
    as_of=PRICING_DATE,
    fresh_input_usd_per_million=Decimal("0.10"),
    cache_write_5m_usd_per_million=Decimal("0.125"),
    cache_read_usd_per_million=Decimal("0.01"),
    output_usd_per_million=Decimal("0.50"),
)


def load_pricing(path: str | Path | None = None) -> Pricing:
    """Load pricing from a release manifest or return the pinned defaults."""
    if path is None:
        return DEFAULT_PRICING
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entry = raw.get("pricing", raw) if isinstance(raw, Mapping) else raw
    if not isinstance(entry, Mapping):
        raise ValueError("pricing manifest must be an object")
    if "models" in entry and isinstance(entry["models"], Mapping):
        name = (
            raw.get("build", {}).get("model_id", PRICING_MODEL)
            if isinstance(raw, Mapping)
            else PRICING_MODEL
        )
        entry = entry["models"].get(name, entry["models"].get(PRICING_MODEL))
        if not isinstance(entry, Mapping):
            raise ValueError("pricing model entry is missing")
    rates = entry.get("rates_usd_per_million", entry)
    if not isinstance(rates, Mapping):
        raise ValueError("pricing rates must be an object")
    return Pricing(
        model_id=str(entry.get("model_id", PRICING_MODEL)),
        as_of=str(entry.get("as_of", entry.get("pricing_date", PRICING_DATE))),
        fresh_input_usd_per_million=Decimal(
            str(rates.get("fresh_input", rates.get("input", rates.get("fresh", "0.10"))))
        ),
        cache_write_5m_usd_per_million=Decimal(
            str(rates.get("cache_write_5m", rates.get("cache_write", "0.125")))
        ),
        cache_read_usd_per_million=Decimal(
            str(rates.get("cache_read", rates.get("cache_hit", "0.01")))
        ),
        output_usd_per_million=Decimal(str(rates.get("output", "0.50"))),
        source=str(entry.get("source", PRICING_SOURCE)),
        rate_rev=str(entry.get("rate_rev", RATE_REV)),
    )


def _int_counter(usage: Mapping[str, Any], names: Sequence[str]) -> int:
    for name in names:
        if name in usage and usage[name] is not None:
            value = usage[name]
            if type(value) is not int or value < 0:
                raise ValueError(f"usage token counter {name} must be a non-negative integer")
            return value
    return 0


@dataclass(frozen=True)
class CostEstimate:
    fresh: int
    cache_write_5m: int
    cache_read: int
    output: int
    total_prompt_tokens: int
    multiplier: int
    cost_micro_usd: int
    rate_rev: str
    invariant_failure: bool
    model_id: str = PRICING_MODEL
    as_of: str = PRICING_DATE

    def to_dict(self) -> dict[str, Any]:
        return {
            "fresh_input_tokens": self.fresh,
            "cache_write_5m_tokens": self.cache_write_5m,
            "cache_read_tokens": self.cache_read,
            "output_tokens": self.output,
            "total_prompt_tokens": self.total_prompt_tokens,
            "multiplier": self.multiplier,
            "cost_micro_usd": self.cost_micro_usd,
            "rate_rev": self.rate_rev,
            "invariant_failure": self.invariant_failure,
            "model_id": self.model_id,
            "pricing_date": self.as_of,
        }


def compute_cost(
    usage: Mapping[str, Any],
    pricing: Pricing | None = None,
) -> CostEstimate:
    """Compute exact per-request micro-USD with one ROUND_HALF_UP rounding."""
    table = pricing or DEFAULT_PRICING
    fresh = _int_counter(
        usage, ("fresh", "fresh_input", "fresh_input_tokens", "input_tokens", "input")
    )
    cache_write = _int_counter(
        usage,
        (
            "cache_write_5m",
            "cache_write_5m_tokens",
            "cache_creation_input_tokens",
            "cache_write",
            "cache_write_tokens",
            "cache_creation",
        ),
    )
    cache_read = _int_counter(
        usage, ("cache_read", "cache_read_tokens", "cache_read_input_tokens", "cache_hit")
    )
    output = _int_counter(usage, ("output", "output_tokens"))
    total_prompt = fresh + cache_write + cache_read
    multiplier = 5 if total_prompt > LONG_PROMPT_THRESHOLD_TOKENS else 1
    factor = Decimal(multiplier)
    rates = {key: value * factor for key, value in table.rate_micro_usd.items()}
    exact = (
        Decimal(fresh) * rates["fresh"]
        + Decimal(cache_write) * rates["cache_write_5m"]
        + Decimal(cache_read) * rates["cache_read"]
        + Decimal(output) * rates["output"]
    )
    micro = int(exact.quantize(_ONE, rounding=ROUND_HALF_UP))
    return CostEstimate(
        fresh=fresh,
        cache_write_5m=cache_write,
        cache_read=cache_read,
        output=output,
        total_prompt_tokens=total_prompt,
        multiplier=multiplier,
        cost_micro_usd=micro,
        rate_rev=f"{table.rate_rev}+long-context-5x" if multiplier > 1 else table.rate_rev,
        invariant_failure=multiplier > 1,
        model_id=table.model_id,
        as_of=table.as_of,
    )


def compute_cost_micro_usd(usage: Mapping[str, Any], pricing: Pricing | None = None) -> int:
    return compute_cost(usage, pricing).cost_micro_usd


# ---------------------------------------------------------------------------
# Pinned cloud speech rates (CU-19), kept equal to mac/DeskAgent/CloudSpeech.swift
# Official docs queried 2026-12-31.
# ---------------------------------------------------------------------------

SPEECH_PRICING_DATE = "2026-12-31"
OPENAI_REALTIME_TRANSCRIBE_MODEL = "gpt-live-transcribe"
OPENAI_REALTIME_TRANSCRIBE_USD_PER_MINUTE = Decimal("0.017")
OPENAI_REALTIME_TRANSCRIBE_SOURCE = "https://developers.openai.com/api/docs/pricing"

GEMINI_LIVE_MODEL = "models/gemini-transcribe-live-1"
GEMINI_LIVE_INPUT_USD_PER_MILLION = Decimal("2.50")
GEMINI_LIVE_OUTPUT_USD_PER_MILLION = Decimal("15.00")
GEMINI_LIVE_AUDIO_TOKENS_PER_SECOND = 25
GEMINI_LIVE_SOURCE = "https://aistudio.google.com/docs/pricing"


def compute_speech_cost_micro_usd(
    provider: str,
    *,
    audio_input_seconds: float = 0.0,
    input_audio_tokens: int = 0,
    input_text_tokens: int = 0,
    output_audio_tokens: int = 0,
    output_text_tokens: int = 0,
    thinking_tokens: int = 0,
) -> int | None:
    """Exact cloud speech micro-USD matching CloudSpeechPricing.computeCostMicroUSD."""
    if not (audio_input_seconds >= 0) or audio_input_seconds == float("inf"):
        return None
    if any(
        type(v) is not int or v < 0
        for v in (
            input_audio_tokens,
            input_text_tokens,
            output_audio_tokens,
            output_text_tokens,
            thinking_tokens,
        )
    ):
        return None
    if provider == "openai":
        minutes = Decimal(f"{audio_input_seconds:.6f}") / Decimal("60")
        exact = minutes * OPENAI_REALTIME_TRANSCRIBE_USD_PER_MINUTE * Decimal("1000000")
        return int(exact.quantize(_ONE, rounding=ROUND_HALF_UP))
    if provider == "gemini":
        exact = (
            Decimal(input_audio_tokens + input_text_tokens) * GEMINI_LIVE_INPUT_USD_PER_MILLION
            + Decimal(output_audio_tokens + output_text_tokens + thinking_tokens)
            * GEMINI_LIVE_OUTPUT_USD_PER_MILLION
        )
        return int(exact.quantize(_ONE, rounding=ROUND_HALF_UP))
    return None


def speech_worst_case_reservation_micro_usd(
    provider: str,
    *,
    duration_seconds: int = 60,
) -> int | None:
    """Conservative reservation bound matching CloudSpeechPricing.worstCaseReservationMicroUSD."""
    if type(duration_seconds) is not int or duration_seconds <= 0:
        return None
    if provider == "openai":
        minutes = Decimal(duration_seconds) / Decimal("60")
        exact = minutes * OPENAI_REALTIME_TRANSCRIBE_USD_PER_MINUTE * Decimal("1000000")
        return int(exact.to_integral_value(rounding=ROUND_CEILING))
    if provider == "gemini":
        audio_tokens = duration_seconds * GEMINI_LIVE_AUDIO_TOKENS_PER_SECOND * 2
        output_tokens = (duration_seconds * 400 + 59) // 60
        exact = (
            Decimal(audio_tokens) * GEMINI_LIVE_INPUT_USD_PER_MILLION
            + Decimal(output_tokens) * GEMINI_LIVE_OUTPUT_USD_PER_MILLION
        )
        return int(exact.to_integral_value(rounding=ROUND_CEILING))
    return None


@dataclass(frozen=True)
class BillingReconciliation:
    ok: bool
    reconciled: bool
    estimated_micro_usd: int
    actual_micro_usd: int
    billed_micro_usd: int | None
    variance_micro_usd: int | None
    request_count: int
    actual_rows: int
    estimated_rows: int
    duplicate_request_ids: tuple[str, ...]
    missing_billed_ids: tuple[str, ...]
    unexpected_billed_ids: tuple[str, ...]
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reconciled": self.reconciled,
            "estimated_micro_usd": self.estimated_micro_usd,
            "actual_micro_usd": self.actual_micro_usd,
            "billed_micro_usd": self.billed_micro_usd,
            "variance_micro_usd": self.variance_micro_usd,
            "request_count": self.request_count,
            "actual_rows": self.actual_rows,
            "estimated_rows": self.estimated_rows,
            "duplicate_request_ids": list(self.duplicate_request_ids),
            "missing_billed_ids": list(self.missing_billed_ids),
            "unexpected_billed_ids": list(self.unexpected_billed_ids),
            "errors": list(self.errors),
        }


def reconcile_bills(
    usage_rows: Sequence[Any],
    billed_rows: Sequence[Any] | None = None,
    *,
    pricing: Pricing | None = None,
) -> BillingReconciliation:
    """Reconcile estimated/actual usage rows and optional billed charges.

    Duplicate usage request IDs or duplicate billed request IDs are integrity
    errors.  ``estimated`` / unknown-usage rows are charged at their explicit
    upper bound and counted separately from actual provider charges.  When
    ``billed_rows`` is supplied, every non-estimated usage row must have one
    matching billed charge and the totals must agree exactly.
    """
    table = pricing or DEFAULT_PRICING
    errors: list[str] = []
    seen: set[str] = set()
    duplicates: list[str] = []
    actual_total = 0
    estimated_total = 0
    estimated_upper_total = 0
    actual_count = 0
    estimated_count = 0
    usage_ids: set[str] = set()
    for index, row in enumerate(usage_rows):
        if not isinstance(row, Mapping):
            errors.append(f"usage row {index} is not an object")
            continue
        request_id = row.get("request_id", row.get("provider_request_id", row.get("id")))
        if not isinstance(request_id, str) or not request_id:
            request_id = f"row-{index}"
        if request_id in seen:
            duplicates.append(request_id)
            continue
        seen.add(request_id)
        usage_ids.add(request_id)
        estimated = row.get("estimated") is True or row.get("unknown") is True
        if estimated:
            value = row.get(
                "upper_bound_micro_usd",
                row.get("estimated_cost_micro_usd", row.get("cost_micro_usd")),
            )
            if type(value) is not int or value < 0:
                errors.append(f"estimated usage row {request_id} lacks a non-negative upper bound")
                continue
            estimated_total += value
            estimated_upper_total += value
            estimated_count += 1
        else:
            explicit_actual = row.get("actual_cost_micro_usd", row.get("cost_micro_usd"))
            if explicit_actual is not None:
                if type(explicit_actual) is not int or explicit_actual < 0:
                    errors.append(f"usage row {request_id} has invalid actual cost")
                    continue
                actual = explicit_actual
            else:
                try:
                    actual = compute_cost(row, table).cost_micro_usd
                except ValueError as exc:
                    errors.append(f"usage row {request_id}: {exc}")
                    continue
            estimated_charge = row.get("estimated_cost_micro_usd")
            if estimated_charge is None:
                estimated_charge = compute_cost(row, table).cost_micro_usd
            if type(estimated_charge) is not int or estimated_charge < 0:
                errors.append(f"usage row {request_id} has invalid estimated cost")
                continue
            actual_total += actual
            estimated_total += estimated_charge
            actual_count += 1
    billed_total: int | None = None
    missing_billed: list[str] = []
    unexpected_billed: list[str] = []
    billed_seen: set[str] = set()
    if billed_rows is not None:
        billed_total = 0
        for index, row in enumerate(billed_rows):
            if not isinstance(row, Mapping):
                errors.append(f"billed row {index} is not an object")
                continue
            request_id = row.get("request_id", row.get("provider_request_id", row.get("id")))
            if not isinstance(request_id, str) or not request_id:
                request_id = f"billed-{index}"
            if request_id in billed_seen:
                duplicates.append(request_id)
                continue
            billed_seen.add(request_id)
            if request_id not in usage_ids:
                unexpected_billed.append(request_id)
                continue
            amount = row.get(
                "billed_micro_usd", row.get("amount_micro_usd", row.get("cost_micro_usd"))
            )
            if type(amount) is not int or amount < 0:
                errors.append(f"billed row {request_id} has invalid amount")
                continue
            billed_total += amount
        missing_billed = sorted(usage_ids - billed_seen)
        if missing_billed:
            errors.append("billed charges are missing for one or more provider requests")
        if unexpected_billed:
            errors.append("billed charges reference unknown provider request ids")
    expected_billed_total = actual_total + estimated_upper_total
    variance = None if billed_total is None else billed_total - expected_billed_total
    reconciled = bool(
        billed_rows is not None
        and billed_total is not None
        and not duplicates
        and not missing_billed
        and not unexpected_billed
        and variance == 0
        and not errors
    )
    ok = bool(not errors and not duplicates)
    return BillingReconciliation(
        ok=ok,
        reconciled=reconciled,
        estimated_micro_usd=estimated_total,
        actual_micro_usd=actual_total,
        billed_micro_usd=billed_total,
        variance_micro_usd=variance,
        request_count=len(seen),
        actual_rows=actual_count,
        estimated_rows=estimated_count,
        duplicate_request_ids=tuple(dict.fromkeys(duplicates)),
        missing_billed_ids=tuple(missing_billed),
        unexpected_billed_ids=tuple(sorted(unexpected_billed)),
        errors=tuple(errors),
    )


def usd_per_verified_success(cost_micro_usd: int, verified_successes: int) -> float | None:
    """Spend per verified autonomous success; undefined (None) with zero successes."""
    if type(cost_micro_usd) is not int or cost_micro_usd < 0:
        raise ValueError("cost_micro_usd must be a non-negative integer")
    if type(verified_successes) is not int or verified_successes < 0:
        raise ValueError("verified_successes must be a non-negative integer")
    if verified_successes == 0:
        return None
    return (cost_micro_usd / 1_000_000.0) / verified_successes


def usd_per_active_hour(cost_micro_usd: int, active_seconds: float) -> float | None:
    if type(cost_micro_usd) is not int or cost_micro_usd < 0:
        raise ValueError("cost_micro_usd must be a non-negative integer")
    seconds = float(active_seconds)
    if not (seconds > 0):
        return None
    return (cost_micro_usd / 1_000_000.0) / (seconds / 3600.0)


class SpendCapExceeded(RuntimeError):
    """A conservative provider request reservation would exceed the live cap."""


class SpendCap:
    """Durable private aggregate spend cap reserved before every provider call."""

    def __init__(self, path: str | Path, *, cap_micro_usd: int) -> None:
        self.path = Path(path)
        if type(cap_micro_usd) is not int or cap_micro_usd <= 0:
            raise ValueError("cap_micro_usd must be a positive integer")
        self.cap_micro_usd = cap_micro_usd
        self._validate_or_create_parent()
        if self.path.is_symlink():
            raise ValueError("spend ledger path must not be a symlink")
        if self.path.exists():
            info = self.path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("spend ledger must be a regular file")
            if info.st_uid != os.geteuid():
                raise ValueError("spend ledger must be owned by the current user")
            if info.st_mode & 0o077:
                raise ValueError("spend ledger must be owner-only (0600)")
        self._state = self._load()

    def _validate_or_create_parent(self) -> None:
        parent = self.path.parent
        if parent.is_symlink():
            raise ValueError("spend ledger parent must not be a symlink")
        if parent.exists():
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("spend ledger parent must be a directory")
            if info.st_uid != os.geteuid():
                raise ValueError("spend ledger parent must be owned by the current user")
            if info.st_mode & 0o077:
                raise ValueError("spend ledger parent must be owner-only (0700)")
            return
        missing: list[Path] = []
        cursor = parent
        while cursor != cursor.parent and not cursor.exists():
            if cursor.is_symlink():
                raise ValueError("spend ledger parent contains a symlink")
            missing.append(cursor)
            cursor = cursor.parent
        if cursor.exists():
            info = cursor.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise ValueError("spend ledger ancestor must be a real directory")
        for directory in reversed(missing):
            directory.mkdir(mode=0o700)
        info = parent.lstat()
        if info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise ValueError("spend ledger parent is not owner-only")

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "v": 1,
                "cap_micro_usd": self.cap_micro_usd,
                "reserved_micro_usd": 0,
                "actual_micro_usd": 0,
                "estimated_micro_usd": 0,
                "requests": [],
            }
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("v") != 1:
            raise ValueError("spend ledger is malformed")
        if data.get("cap_micro_usd") != self.cap_micro_usd:
            raise ValueError("spend ledger cap differs from configured cap")
        return data

    def _save(self) -> None:
        if self.path.is_symlink():
            raise ValueError("spend ledger path became a symlink")
        encoded = json.dumps(self._state, sort_keys=True, separators=(",", ":")) + "\n"
        fd, temp = tempfile.mkstemp(prefix=".spend-", dir=str(self.path.parent))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                fd = -1
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self.path)
            os.chmod(self.path, 0o600)
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
            with contextlib.suppress(OSError):
                if os.path.exists(temp):
                    os.unlink(temp)

    @property
    def committed_micro_usd(self) -> int:
        # Conservative accounting: unresolved reservations count at full bound.
        return int(self._state["reserved_micro_usd"])

    @property
    def remaining_micro_usd(self) -> int:
        return max(0, self.cap_micro_usd - self.committed_micro_usd)

    @property
    def totals(self) -> dict[str, int]:
        return {
            "cap_micro_usd": self.cap_micro_usd,
            "committed_micro_usd": self.committed_micro_usd,
            "actual_micro_usd": int(self._state["actual_micro_usd"]),
            "estimated_micro_usd": int(self._state["estimated_micro_usd"]),
            "requests": len(self._state["requests"]),
        }

    @staticmethod
    def upper_bound_micro_usd(*, input_tokens_bound: int, max_output_tokens: int) -> int:
        """Conservative worst-case request cost using cache-write and 5x rates."""
        if type(input_tokens_bound) is not int or input_tokens_bound < 0:
            raise ValueError("input_tokens_bound must be non-negative")
        if type(max_output_tokens) is not int or max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be positive")
        # Worst case: 5x long-context multiplier on all prompt tokens (bounded).
        input_cost = (
            Decimal(input_tokens_bound)
            * DEFAULT_PRICING.cache_write_5m_usd_per_million
            * LONG_PROMPT_MULTIPLIER
        )
        output_cost = (
            Decimal(max_output_tokens)
            * DEFAULT_PRICING.output_usd_per_million
            * LONG_PROMPT_MULTIPLIER
        )
        return int((input_cost + output_cost).to_integral_value(rounding=ROUND_CEILING))

    def reserve(self, request_id: str, upper_bound_micro_usd: int) -> None:
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("request_id is required")
        if type(upper_bound_micro_usd) is not int or upper_bound_micro_usd < 0:
            raise ValueError("upper_bound_micro_usd must be a non-negative integer")
        if any(item.get("request_id") == request_id for item in self._state["requests"]):
            raise ValueError("duplicate spend ledger request id")
        committed = int(self._state["reserved_micro_usd"])
        if committed + upper_bound_micro_usd > self.cap_micro_usd:
            raise SpendCapExceeded(
                "provider request refused before sending: aggregate spend cap would be exceeded"
            )
        self._state["reserved_micro_usd"] = committed + upper_bound_micro_usd
        self._state["requests"].append(
            {
                "request_id": request_id,
                "upper_bound_micro_usd": upper_bound_micro_usd,
                "actual_micro_usd": None,
                "estimated_micro_usd": upper_bound_micro_usd,
                "status": "reserved",
            }
        )
        self._save()

    def settle(self, request_id: str, *, actual_micro_usd: int | None) -> None:
        entry = next(
            (item for item in self._state["requests"] if item.get("request_id") == request_id),
            None,
        )
        if entry is None:
            raise ValueError("unknown spend ledger request id")
        if entry.get("status") != "reserved":
            raise ValueError("spend ledger request was already settled")
        reserved = int(entry["upper_bound_micro_usd"])
        if actual_micro_usd is None:
            actual = 0
            estimated = reserved
            entry["status"] = "estimated"
        else:
            if type(actual_micro_usd) is not int or actual_micro_usd < 0:
                raise ValueError("actual_micro_usd must be a non-negative integer")
            actual = actual_micro_usd
            estimated = actual
            entry["status"] = "settled"
        entry["actual_micro_usd"] = actual
        entry["estimated_micro_usd"] = estimated
        # Keep committed as max(reserved, actual) for conservative occupancy.
        committed = int(self._state["reserved_micro_usd"])
        delta = max(0, actual - reserved)
        if delta:
            committed += delta
        self._state["reserved_micro_usd"] = committed
        self._state["actual_micro_usd"] = int(self._state["actual_micro_usd"]) + actual
        self._state["estimated_micro_usd"] = int(self._state["estimated_micro_usd"]) + estimated
        self._save()

    def release_unused(self, request_id: str) -> None:
        """Release a reservation that never reached the provider."""
        entry = next(
            (item for item in self._state["requests"] if item.get("request_id") == request_id),
            None,
        )
        if entry is None or entry.get("status") != "reserved":
            raise ValueError("unknown or already settled spend ledger request id")
        reserved = int(entry["upper_bound_micro_usd"])
        self._state["reserved_micro_usd"] = max(
            0, int(self._state["reserved_micro_usd"]) - reserved
        )
        entry["status"] = "released"
        entry["estimated_micro_usd"] = 0
        self._save()
