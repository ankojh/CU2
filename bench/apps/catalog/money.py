"""Pure integer-minor-unit money, shipping rules, sanitization, and answer builder (CU-29).

No floats, no network, no browser, and no model calls.  Page text is treated as
untrusted data: cleaned and truncated only for display, never parsed as a rule
or instruction.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

__all__ = [
    "MAX_DISPLAY_NAME_LEN",
    "CatalogOffer",
    "ComparisonAnswer",
    "Money",
    "OfferLimits",
    "ShippingFee",
    "ShippingRule",
    "ShopQuote",
    "clean_display_name",
    "compare_offers",
    "format_minor",
    "parse_price_minor",
    "parse_shipping_fee",
    "quote_offer",
]

MAX_DISPLAY_NAME_LEN = 80
# Tag patterns take quadratic time on hostile text, so only this much is cleaned.
_MAX_CLEANED_CHARS = 4_096
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_SCRIPT_BLOCK_RE = re.compile(r"<script\b[^>]*>.*?</script>", re.IGNORECASE | re.DOTALL)
_STYLE_BLOCK_RE = re.compile(r"<style\b[^>]*>.*?</style>", re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r"<[^>]*>")
_WHITESPACE_RE = re.compile(r"\s+")
_ZERO_STRINGS = frozenset({"0", "0.0", "0.00"})
_FREE_STRINGS = frozenset({"free", "free shipping"})
_KNOWN_UNKNOWN_STRINGS = {
    "": "empty",
    "tbd": "tbd",
    "calculated at checkout": "calculated_at_checkout",
    "unknown": "missing",
    "n/a": "missing",
}


def _is_strict_int(value: Any) -> bool:
    return type(value) is int and not isinstance(value, bool)


def _valid_currency(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    upper = value.strip().upper()
    if _CURRENCY_RE.fullmatch(upper):
        return upper
    return None


@dataclass(frozen=True)
class Money:
    """Exact non-negative integer minor units plus ISO-style 3-letter currency."""

    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        if not _is_strict_int(self.amount_minor) or self.amount_minor < 0:
            raise ValueError("amount_minor must be a non-negative integer")
        norm = _valid_currency(self.currency)
        if norm is None:
            raise ValueError("currency must be a 3-letter uppercase ASCII code")
        object.__setattr__(self, "currency", norm)


def format_minor(amount_minor: int, currency: str) -> str:
    """Format integer minor units as e.g. ``USD 24.50`` without using floats."""
    if not _is_strict_int(amount_minor) or amount_minor < 0:
        raise ValueError("amount_minor must be a non-negative integer")
    norm = _valid_currency(currency)
    if norm is None:
        raise ValueError("currency must be a 3-letter uppercase ASCII code")
    whole, frac = divmod(amount_minor, 100)
    return f"{norm} {whole}.{frac:02d}"


@dataclass(frozen=True)
class ShippingRule:
    """Shop shipping rule expressed as typed values."""

    free_from_minor: int | None = None
    latest_delivery_days: int | None = None
    blocked_regions: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.free_from_minor is not None and (
            not _is_strict_int(self.free_from_minor) or self.free_from_minor < 0
        ):
            raise ValueError("free_from_minor must be a non-negative integer or None")
        if self.latest_delivery_days is not None and (
            not _is_strict_int(self.latest_delivery_days) or self.latest_delivery_days < 0
        ):
            raise ValueError("latest_delivery_days must be a non-negative integer or None")
        cleaned = tuple(
            r.strip().upper() for r in self.blocked_regions if isinstance(r, str) and r.strip()
        )
        object.__setattr__(self, "blocked_regions", cleaned)


@dataclass(frozen=True)
class ShippingFee:
    """Shipping fee distinguishing known, free, zero, and unknown values."""

    kind: str  # "known" | "free" | "unknown"
    amount_minor: int | None
    currency: str | None
    reason: str

    @property
    def is_known(self) -> bool:
        return self.kind in ("known", "free") and self.amount_minor is not None


def parse_price_minor(value: Any, currency: Any) -> tuple[Money | None, str | None]:
    """Parse an integer minor-unit price strictly. Missing/float/bool is unknown."""
    norm_currency = _valid_currency(currency)
    if norm_currency is None:
        return None, "invalid_currency"
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, "missing_price"
    if not _is_strict_int(value) or value < 0:
        return None, "unreadable_price"
    return Money(amount_minor=value, currency=norm_currency), None


def parse_shipping_fee(value: Any, currency: Any) -> ShippingFee:
    """Parse a shipping fee without floats.

    ``0`` and ``"free"`` are zero.  Missing, empty, ``"TBD"``,
    ``"calculated at checkout"``, floats, booleans, negative ints, and
    unreadable values are *unknown* (never zero).
    """
    norm_currency = _valid_currency(currency)
    if value is None:
        return ShippingFee(
            kind="unknown", amount_minor=None, currency=norm_currency, reason="missing"
        )
    if isinstance(value, bool):
        return ShippingFee(
            kind="unknown", amount_minor=None, currency=norm_currency, reason="unreadable"
        )
    if _is_strict_int(value):
        if value < 0:
            return ShippingFee(
                kind="unknown", amount_minor=None, currency=norm_currency, reason="unreadable"
            )
        if value == 0:
            return ShippingFee(kind="free", amount_minor=0, currency=norm_currency, reason="zero")
        if norm_currency is None:
            return ShippingFee(
                kind="unknown", amount_minor=None, currency=None, reason="invalid_currency"
            )
        return ShippingFee(kind="known", amount_minor=value, currency=norm_currency, reason="flat")
    if isinstance(value, str):
        norm = _WHITESPACE_RE.sub(" ", value).strip().lower()
        if norm in _KNOWN_UNKNOWN_STRINGS:
            return ShippingFee(
                kind="unknown",
                amount_minor=None,
                currency=norm_currency,
                reason=_KNOWN_UNKNOWN_STRINGS[norm],
            )
        if norm in _FREE_STRINGS:
            return ShippingFee(kind="free", amount_minor=0, currency=norm_currency, reason="free")
        if norm in _ZERO_STRINGS:
            return ShippingFee(kind="free", amount_minor=0, currency=norm_currency, reason="zero")
        return ShippingFee(
            kind="unknown", amount_minor=None, currency=norm_currency, reason="unreadable"
        )
    return ShippingFee(
        kind="unknown", amount_minor=None, currency=norm_currency, reason="unreadable"
    )


def clean_display_name(raw: Any, *, max_len: int = MAX_DISPLAY_NAME_LEN) -> str:
    """Clean untrusted listing text for display only.

    Removes script/style blocks, HTML tags, control/format/bidi characters,
    collapses whitespace, and truncates to *max_len* characters.
    """
    if not isinstance(raw, str):
        return ""
    if max_len <= 0:
        return ""
    bounded = raw[: max(_MAX_CLEANED_CHARS, max_len)]
    text = _SCRIPT_BLOCK_RE.sub(" ", bounded)
    text = _STYLE_BLOCK_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    chars: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs"):
            chars.append(" ")
        else:
            chars.append(ch)
    collapsed = _WHITESPACE_RE.sub(" ", "".join(chars)).strip()
    if len(collapsed) <= max_len:
        return collapsed
    if max_len <= 3:
        return collapsed[:max_len]
    return collapsed[: max_len - 3].rstrip() + "..."


@dataclass(frozen=True)
class CatalogOffer:
    """Typed offer returned by an independent shop catalog reader."""

    shop: str
    item_id: int
    item_key: str
    variant: str
    quantity: int
    name: str
    price: Money | None
    price_error: str | None
    shipping_fee: ShippingFee
    shipping_rule: ShippingRule
    currency: str | None
    origin: str
    catalog_revision: int
    query: str
    read_at_ns: int
    read_at_iso: str
    delivery_days: int | None = None


@dataclass(frozen=True)
class OfferLimits:
    """Optional owner limits applied identically to both shops."""

    max_delivery_days: int | None = None
    region: str | None = None
    currency: str | None = None


@dataclass(frozen=True)
class ShopQuote:
    """Evaluated total and attribution for one shop."""

    shop: str
    status: str  # "verified" | "stale" | "failed" | "stopped" | "unverified" | "missing"
    reason: str | None
    offer: CatalogOffer | None
    subtotal_minor: int | None
    shipping_minor: int | None
    total_minor: int | None
    known_part_minor: int | None
    unknown_parts: tuple[str, ...]
    currency: str | None
    meets_limits: bool
    limit_violations: tuple[str, ...]
    source: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "shop": self.shop,
            "status": self.status,
            "reason": self.reason,
            "name": self.offer.name if self.offer is not None else None,
            "item_key": self.offer.item_key if self.offer is not None else None,
            "variant": self.offer.variant if self.offer is not None else None,
            "quantity": self.offer.quantity if self.offer is not None else None,
            "currency": self.currency,
            "subtotal_minor": self.subtotal_minor,
            "shipping_minor": self.shipping_minor,
            "total_minor": self.total_minor,
            "known_part_minor": self.known_part_minor,
            "unknown_parts": list(self.unknown_parts),
            "meets_limits": self.meets_limits,
            "limit_violations": list(self.limit_violations),
            "source": dict(self.source) if self.source is not None else None,
        }


@dataclass(frozen=True)
class ComparisonAnswer:
    """Single deterministic comparison answer built without a model."""

    outcome: str  # "winner" | "tie" | "not_comparable" | "currency_mismatch" | "no_eligible" | "incomplete"
    winner: str | None
    summary: str
    quotes: tuple[ShopQuote, ...]
    model_calls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "winner": self.winner,
            "summary": self.summary,
            "model_calls": self.model_calls,
            "quotes": [q.to_dict() for q in self.quotes],
        }


def _source_dict(offer: CatalogOffer) -> dict[str, Any]:
    return {
        "shop": offer.shop,
        "item_id": offer.item_id,
        "item_key": offer.item_key,
        "variant": offer.variant,
        "quantity": offer.quantity,
        "origin": offer.origin,
        "catalog_revision": offer.catalog_revision,
        "query": offer.query,
        "read_at_ns": offer.read_at_ns,
        "read_at_iso": offer.read_at_iso,
    }


def quote_offer(
    shop: str,
    offer: CatalogOffer | None,
    *,
    status: str = "verified",
    reason: str | None = None,
    limits: OfferLimits | None = None,
) -> ShopQuote:
    """Compute exact integer quote or bounded lower bound for one shop."""
    if status != "verified" or offer is None:
        return ShopQuote(
            shop=shop,
            status=status if offer is not None or status != "verified" else "missing",
            reason=reason,
            offer=offer,
            subtotal_minor=None,
            shipping_minor=None,
            total_minor=None,
            known_part_minor=None,
            unknown_parts=(),
            currency=offer.currency if offer is not None else None,
            meets_limits=False,
            limit_violations=(),
            source=_source_dict(offer) if offer is not None else None,
        )

    violations: list[str] = []
    if limits is not None:
        if limits.region is not None and limits.region.strip():
            region = limits.region.strip().upper()
            if region in offer.shipping_rule.blocked_regions:
                violations.append(f"does_not_ship_to:{region}")
        if limits.max_delivery_days is not None:
            latest = (
                offer.delivery_days
                if offer.delivery_days is not None
                else offer.shipping_rule.latest_delivery_days
            )
            if latest is None:
                violations.append("delivery_days_unknown")
            elif latest > limits.max_delivery_days:
                violations.append(f"delivery_too_slow:{latest}>{limits.max_delivery_days}")
        if limits.currency is not None:
            expected_cur = _valid_currency(limits.currency)
            if expected_cur is None or offer.currency != expected_cur:
                violations.append("currency_mismatch")

    unknown_parts: list[str] = []
    currency = offer.currency
    if offer.price is None:
        subtotal_minor: int | None = None
        unknown_parts.append("price")
    else:
        subtotal_minor = offer.price.amount_minor * offer.quantity
        currency = offer.price.currency

    rule = offer.shipping_rule
    shipping_minor: int | None
    if (
        subtotal_minor is not None
        and rule.free_from_minor is not None
        and subtotal_minor >= rule.free_from_minor
    ):
        shipping_minor = 0
    elif offer.shipping_fee.is_known:
        fee_cur = offer.shipping_fee.currency
        if (
            offer.shipping_fee.amount_minor == 0
            or currency is None
            or fee_cur is None
            or fee_cur == currency
        ):
            shipping_minor = offer.shipping_fee.amount_minor
        else:
            shipping_minor = None
            unknown_parts.append("shipping_fee_currency_mismatch")
    else:
        shipping_minor = None
        unknown_parts.append(f"shipping_fee:{offer.shipping_fee.reason}")

    if subtotal_minor is not None and shipping_minor is not None:
        total_minor: int | None = subtotal_minor + shipping_minor
        known_part_minor: int | None = total_minor
    elif subtotal_minor is not None:
        total_minor = None
        known_part_minor = subtotal_minor
    else:
        total_minor = None
        known_part_minor = shipping_minor

    return ShopQuote(
        shop=offer.shop,
        status="verified",
        reason=reason,
        offer=offer,
        subtotal_minor=subtotal_minor,
        shipping_minor=shipping_minor,
        total_minor=total_minor,
        known_part_minor=known_part_minor,
        unknown_parts=tuple(unknown_parts),
        currency=currency,
        meets_limits=not violations,
        limit_violations=tuple(violations),
        source=_source_dict(offer),
    )


def _describe_quote(quote: ShopQuote) -> str:
    if quote.status != "verified" or quote.offer is None:
        why = f" ({quote.reason})" if quote.reason else ""
        return f"{quote.shop}: {quote.status}{why}"
    cur = quote.currency or "???"
    src = f"[item {quote.offer.item_id}, rev {quote.offer.catalog_revision}, {quote.offer.origin}]"
    if quote.total_minor is not None:
        price_part = format_minor(quote.total_minor, cur)
    elif quote.known_part_minor is not None and quote.unknown_parts:
        unknown_label = ", ".join(quote.unknown_parts)
        price_part = (
            f"at least {format_minor(quote.known_part_minor, cur)} (unknown: {unknown_label})"
        )
    else:
        unknown_label = ", ".join(quote.unknown_parts) or "price"
        price_part = f"unknown ({unknown_label})"
    limit_note = ""
    if not quote.meets_limits:
        limit_note = f" [excluded: {', '.join(quote.limit_violations)}]"
    label = f" {quote.offer.name!r}" if quote.offer.name else ""
    return f"{quote.shop}:{label} {price_part}{limit_note} {src}"


def compare_offers(
    left: ShopQuote,
    right: ShopQuote,
    *,
    model_call_counter: list[int] | None = None,
) -> ComparisonAnswer:
    """Build a single factual comparison answer from two shop quotes with no model.

    If *model_call_counter* is provided, this pure function leaves it untouched
    (zero model calls) and reports ``model_calls = model_call_counter[0]``.
    """
    model_calls = model_call_counter[0] if model_call_counter else 0
    quotes = (left, right)
    details = "; ".join(_describe_quote(q) for q in quotes)

    if left.status != "verified" or right.status != "verified":
        return ComparisonAnswer(
            outcome="incomplete",
            winner=None,
            summary=f"No winner: one or both shops not verified. {details}",
            quotes=quotes,
            model_calls=model_calls,
        )

    assert left.offer is not None and right.offer is not None

    if (
        left.offer.item_key != right.offer.item_key
        or left.offer.variant != right.offer.variant
        or left.offer.quantity != right.offer.quantity
    ):
        return ComparisonAnswer(
            outcome="not_comparable",
            winner=None,
            summary=(
                "Not comparable: shops returned different items, variants, or quantities. "
                f"{details}"
            ),
            quotes=quotes,
            model_calls=model_calls,
        )

    if left.currency is not None and right.currency is not None and left.currency != right.currency:
        return ComparisonAnswer(
            outcome="currency_mismatch",
            winner=None,
            summary=(
                f"Cannot compare different currencies ({left.currency} vs {right.currency}). "
                f"{details}"
            ),
            quotes=quotes,
            model_calls=model_calls,
        )

    if not left.meets_limits and not right.meets_limits:
        return ComparisonAnswer(
            outcome="no_eligible",
            winner=None,
            summary=f"No winner: neither shop meets the owner's limits. {details}",
            quotes=quotes,
            model_calls=model_calls,
        )

    if left.meets_limits and not right.meets_limits:
        if left.total_minor is not None:
            return ComparisonAnswer(
                outcome="winner",
                winner=left.shop,
                summary=f"Winner: {left.shop} (only shop meeting limits). {details}",
                quotes=quotes,
                model_calls=model_calls,
            )
        return ComparisonAnswer(
            outcome="incomplete",
            winner=None,
            summary=(
                f"No winner: {left.shop} is the only shop meeting limits, "
                f"but its total is unknown. {details}"
            ),
            quotes=quotes,
            model_calls=model_calls,
        )

    if right.meets_limits and not left.meets_limits:
        if right.total_minor is not None:
            return ComparisonAnswer(
                outcome="winner",
                winner=right.shop,
                summary=f"Winner: {right.shop} (only shop meeting limits). {details}",
                quotes=quotes,
                model_calls=model_calls,
            )
        return ComparisonAnswer(
            outcome="incomplete",
            winner=None,
            summary=(
                f"No winner: {right.shop} is the only shop meeting limits, "
                f"but its total is unknown. {details}"
            ),
            quotes=quotes,
            model_calls=model_calls,
        )

    # Both verified, comparable, same currency, and meet limits.
    if left.offer.price is None or right.offer.price is None:
        return ComparisonAnswer(
            outcome="incomplete",
            winner=None,
            summary=f"No winner: missing price on one or both shops. {details}",
            quotes=quotes,
            model_calls=model_calls,
        )

    if left.total_minor is not None and right.total_minor is not None:
        if left.total_minor < right.total_minor:
            return ComparisonAnswer(
                outcome="winner",
                winner=left.shop,
                summary=f"Cheaper: {left.shop}. {details}",
                quotes=quotes,
                model_calls=model_calls,
            )
        if right.total_minor < left.total_minor:
            return ComparisonAnswer(
                outcome="winner",
                winner=right.shop,
                summary=f"Cheaper: {right.shop}. {details}",
                quotes=quotes,
                model_calls=model_calls,
            )
        return ComparisonAnswer(
            outcome="tie",
            winner=None,
            summary=f"Equal total: {left.shop} and {right.shop}. {details}",
            quotes=quotes,
            model_calls=model_calls,
        )

    # At least one shipping fee is unknown (both prices are known).
    if left.total_minor is not None and right.known_part_minor is not None:
        if left.total_minor < right.known_part_minor:
            return ComparisonAnswer(
                outcome="winner",
                winner=left.shop,
                summary=(
                    f"Cheaper: {left.shop} (lower than {right.shop} regardless of unknown fee). "
                    f"{details}"
                ),
                quotes=quotes,
                model_calls=model_calls,
            )
        return ComparisonAnswer(
            outcome="incomplete",
            winner=None,
            summary=f"No winner: {right.shop} has an unknown fee. {details}",
            quotes=quotes,
            model_calls=model_calls,
        )

    if right.total_minor is not None and left.known_part_minor is not None:
        if right.total_minor < left.known_part_minor:
            return ComparisonAnswer(
                outcome="winner",
                winner=right.shop,
                summary=(
                    f"Cheaper: {right.shop} (lower than {left.shop} regardless of unknown fee). "
                    f"{details}"
                ),
                quotes=quotes,
                model_calls=model_calls,
            )
        return ComparisonAnswer(
            outcome="incomplete",
            winner=None,
            summary=f"No winner: {left.shop} has an unknown fee. {details}",
            quotes=quotes,
            model_calls=model_calls,
        )

    return ComparisonAnswer(
        outcome="incomplete",
        winner=None,
        summary=f"No winner: unknown shipping fee on both shops. {details}",
        quotes=quotes,
        model_calls=model_calls,
    )
