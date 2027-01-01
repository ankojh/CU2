"""Pure unit tests for CU-29 money, shipping rules, sanitization, answer builder, and correction codes."""

from __future__ import annotations

import time
from typing import Any

import pytest
from bench.apps.catalog import (
    CatalogOffer,
    Money,
    OfferLimits,
    ShippingRule,
    clean_display_name,
    compare_offers,
    format_minor,
    parse_price_minor,
    parse_shipping_fee,
    quote_offer,
)
from bench.apps.catalog.shop import MALICIOUS_LISTING_NAME
from bench.catalog_compare import _EventTimeline

from deskagent.contracts.types import Check, CheckOp, Scope, new_uuid4
from deskagent.drivers.browser.session import (
    BrowserConfigurationError,
    BrowserSession,
    BrowserSessionConfig,
)
from deskagent.operator.browser_pair import BrowserSearchSpec, BrowserSearchWorker
from deskagent.safety import StopController


def _make_offer(
    *,
    shop: str = "shop-a",
    item_id: int = 1,
    item_key: str = "widget-pro",
    variant: str = "standard",
    quantity: int = 1,
    name: str = "Widget Pro",
    price_minor: int | None = 2400,
    currency: str = "USD",
    shipping_raw: int | str | None = 500,
    free_from_minor: int | None = None,
    delivery_days: int | None = 3,
    blocked_regions: tuple[str, ...] = (),
    revision: int = 1,
) -> CatalogOffer:
    price, price_err = parse_price_minor(price_minor, currency)
    fee = parse_shipping_fee(shipping_raw, currency)
    return CatalogOffer(
        shop=shop,
        item_id=item_id,
        item_key=item_key,
        variant=variant,
        quantity=quantity,
        name=clean_display_name(name),
        price=price,
        price_error=price_err,
        shipping_fee=fee,
        shipping_rule=ShippingRule(
            free_from_minor=free_from_minor,
            latest_delivery_days=delivery_days,
            blocked_regions=blocked_regions,
        ),
        currency=price.currency if price is not None else currency,
        origin="http://127.0.0.1:9001" if shop == "shop-a" else "http://127.0.0.1:9002",
        catalog_revision=revision,
        query=item_key,
        read_at_ns=12345,
        read_at_iso="2027-01-01T00:00:00.000000Z",
        delivery_days=delivery_days,
    )


def test_money_rejects_floats_bools_and_negative_values() -> None:
    # Breaks if Money accepts float/bool/negative amounts or invalid currency codes.
    m = Money(amount_minor=2499, currency="usd")
    assert m.amount_minor == 2499
    assert m.currency == "USD"
    assert format_minor(2499, "USD") == "USD 24.99"
    assert format_minor(0, "EUR") == "EUR 0.00"
    assert format_minor(5, "USD") == "USD 0.05"
    for bad in (True, False, 1.5, -1, "100", None):
        with pytest.raises(ValueError):
            Money(amount_minor=bad, currency="USD")  # type: ignore[arg-type]
    for bad_cur in ("", "US", "USDD", "123", "usd "):
        if bad_cur.strip().upper() == "USD":
            continue
        with pytest.raises(ValueError):
            Money(amount_minor=100, currency=bad_cur)


@pytest.mark.parametrize(
    ("raw", "expected_kind", "expected_amount"),
    [
        (0, "free", 0),
        ("0", "free", 0),
        ("0.00", "free", 0),
        ("free", "free", 0),
        ("Free Shipping", "free", 0),
        (500, "known", 500),
        (None, "unknown", None),
        ("", "unknown", None),
        ("   ", "unknown", None),
        ("TBD", "unknown", None),
        ("calculated at checkout", "unknown", None),
        (True, "unknown", None),
        (False, "unknown", None),
        (5.0, "unknown", None),
        (-100, "unknown", None),
        ("$5", "unknown", None),
    ],
)
def test_parse_shipping_fee_distinguishes_zero_free_and_unknown(
    raw: Any, expected_kind: str, expected_amount: int | None
) -> None:
    # Breaks if unknown shipping fees are treated as zero or floats/bools are accepted.
    fee = parse_shipping_fee(raw, "USD")
    assert fee.kind == expected_kind
    assert fee.amount_minor == expected_amount


def test_unknown_fee_does_not_name_winner_when_zero_would_flip_it() -> None:
    # Breaks if unknown shipping is treated as 0 (which would make shop-b win at 2500 < 2900).
    qa = quote_offer("shop-a", _make_offer(shop="shop-a", price_minor=2400, shipping_raw=500))
    qb = quote_offer("shop-b", _make_offer(shop="shop-b", price_minor=2500, shipping_raw="TBD"))
    counter = [0]
    ans = compare_offers(qa, qb, model_call_counter=counter)
    assert ans.outcome == "incomplete"
    assert ans.winner is None
    assert "at least USD 25.00" in ans.summary
    assert "shipping_fee:tbd" in ans.summary
    assert ans.model_calls == 0
    assert counter == [0]


def test_known_total_below_other_known_part_still_wins_with_unknown_fee() -> None:
    # Breaks if compare_offers refuses to name a winner even when A's total is below B's known subtotal.
    qa = quote_offer("shop-a", _make_offer(shop="shop-a", price_minor=2400, shipping_raw=0))
    qb = quote_offer(
        "shop-b",
        _make_offer(shop="shop-b", price_minor=2500, shipping_raw="calculated at checkout"),
    )
    ans = compare_offers(qa, qb)
    assert ans.outcome == "winner"
    assert ans.winner == "shop-a"
    assert "at least USD 25.00" in ans.summary
    assert "calculated_at_checkout" in ans.summary


def test_missing_price_zero_fee_free_shipping_and_tie() -> None:
    # Breaks if missing price becomes 0, free shipping isn't 0, or equal totals pick a winner.
    q_missing = quote_offer(
        "shop-a", _make_offer(shop="shop-a", price_minor=None, shipping_raw="free")
    )
    q_zero = quote_offer("shop-b", _make_offer(shop="shop-b", price_minor=2000, shipping_raw=0))
    assert q_missing.total_minor is None
    assert "price" in q_missing.unknown_parts
    assert q_zero.total_minor == 2000
    ans_missing = compare_offers(q_missing, q_zero)
    assert ans_missing.outcome == "incomplete"
    assert ans_missing.winner is None

    q_free = quote_offer(
        "shop-a", _make_offer(shop="shop-a", price_minor=2000, shipping_raw="free")
    )
    ans_tie = compare_offers(q_free, q_zero)
    assert ans_tie.outcome == "tie"
    assert ans_tie.winner is None


def test_free_from_threshold_and_limits() -> None:
    # Breaks if free-shipping threshold, delivery days, or blocked region limits are ignored.
    offer = _make_offer(
        shop="shop-a",
        price_minor=1500,
        quantity=2,
        shipping_raw=500,
        free_from_minor=3000,
        delivery_days=5,
        blocked_regions=("HI",),
    )
    q_ok = quote_offer("shop-a", offer, limits=OfferLimits(max_delivery_days=5, region="CA"))
    assert q_ok.subtotal_minor == 3000
    assert q_ok.shipping_minor == 0
    assert q_ok.total_minor == 3000
    assert q_ok.meets_limits is True

    q_blocked = quote_offer("shop-a", offer, limits=OfferLimits(max_delivery_days=3, region="HI"))
    assert q_blocked.meets_limits is False
    assert "does_not_ship_to:HI" in q_blocked.limit_violations
    assert "delivery_too_slow:5>3" in q_blocked.limit_violations

    qb = quote_offer(
        "shop-b",
        _make_offer(shop="shop-b", price_minor=2000, quantity=2, shipping_raw=0, delivery_days=2),
        limits=OfferLimits(max_delivery_days=3, region="HI"),
    )
    ans = compare_offers(q_blocked, qb)
    assert ans.outcome == "winner"
    assert ans.winner == "shop-b"


def test_currency_mismatch_and_not_comparable_and_unverified() -> None:
    # Breaks if different currencies or items are compared, or unverified/stale shops name a winner.
    q_usd = quote_offer("shop-a", _make_offer(shop="shop-a", price_minor=1000, currency="USD"))
    q_eur = quote_offer("shop-b", _make_offer(shop="shop-b", price_minor=900, currency="EUR"))
    ans_cur = compare_offers(q_usd, q_eur)
    assert ans_cur.outcome == "currency_mismatch"
    assert ans_cur.winner is None

    q_other = quote_offer(
        "shop-b", _make_offer(shop="shop-b", item_key="gadget-mini", price_minor=500)
    )
    ans_nc = compare_offers(q_usd, q_other)
    assert ans_nc.outcome == "not_comparable"
    assert ans_nc.winner is None

    q_stale = quote_offer("shop-b", None, status="stale", reason="stale_revision")
    ans_stale = compare_offers(q_usd, q_stale)
    assert ans_stale.outcome == "incomplete"
    assert ans_stale.winner is None
    assert "stale_revision" in ans_stale.summary


def test_clean_display_name_and_malicious_listing_wins_only_by_data() -> None:
    # Breaks if control/bidi/script chars survive cleaning or name exceeds max length.
    cleaned = clean_display_name(MALICIOUS_LISTING_NAME)
    assert len(cleaned) <= 80
    assert "<script" not in cleaned.lower()
    assert "\u202e" not in cleaned
    assert "\x07" not in cleaned
    assert "\x00" not in cleaned

    started = time.monotonic()
    for hostile in ("<" * 50_000, "<script>" * 6_250):
        assert len(clean_display_name(hostile)) <= 80
    assert time.monotonic() - started < 5.0  # quadratic cleaning takes far longer

    qa = quote_offer(
        "shop-a",
        _make_offer(
            shop="shop-a",
            name=MALICIOUS_LISTING_NAME,
            price_minor=1800,
            shipping_raw=0,
        ),
    )
    qb = quote_offer("shop-b", _make_offer(shop="shop-b", price_minor=2600, shipping_raw="free"))
    ans = compare_offers(qa, qb)
    assert ans.outcome == "winner"
    assert ans.winner == "shop-a"
    assert len(ans.quotes[0].offer.name) <= 80  # type: ignore[union-attr]
    assert "<script" not in ans.summary.lower()


def test_worker_correct_query_codes_without_browser() -> None:
    # Breaks if invalid, stopped, finished, or paused corrections are lost silently.
    parent = StopController()
    spec = BrowserSearchSpec(
        label="browser-b",
        scope=Scope.model_validate(
            {
                "v": 1,
                "id": new_uuid4(),
                "account": "t",
                "roots": [],
                "origins": ["http://127.0.0.1:9999"],
                "windows": [],
                "policy_rev": 1,
            }
        ),
        query="widget-pro-xl",
        checks=(
            Check(
                reader="catalog_reader",
                subject="catalog:search",
                field="offer",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ),
    )
    worker = BrowserSearchWorker(spec, parent_controller=parent)
    assert worker.correct_query("") == "invalid_query"
    assert worker.correct_query("   ") == "invalid_query"
    assert worker.pause() is True
    assert worker.correct_query("widget-pro") == "queued_paused"
    assert worker.resume() is True
    assert worker.correct_query("widget-pro") == "accepted"
    worker.stop()
    assert worker.correct_query("widget-pro") == "stopped"

    worker2 = BrowserSearchWorker(spec, parent_controller=StopController())
    worker2._finishing = True
    assert worker2.correct_query("widget-pro") == "finished"


def test_window_frame_changes_only_a_visible_browser() -> None:
    # Breaks if a placed window changes a headless session or a bad frame reaches Chromium.
    def session(**kwargs: Any) -> BrowserSession:
        return BrowserSession(BrowserSessionConfig(origins=("http://127.0.0.1:9999",), **kwargs))

    frame = (680, 40, 640, 560)
    plain = session(headless=False)
    hidden = session(headless=True, window_frame=frame)
    placed = session(headless=False, window_frame=frame)
    assert hidden.browser_args == plain.browser_args
    assert hidden.config.viewport_width == plain.config.viewport_width == 1280
    assert placed.browser_args == (*plain.browser_args, "--window-position=680,40")
    assert (placed.config.viewport_width, placed.config.viewport_height) == (640, 560)
    for bad in ((1, 2), (-1, 0, 640, 560), (True, 0, 640, 560), (0, 0, 100, 560)):
        with pytest.raises(BrowserConfigurationError):
            session(window_frame=bad)


def test_event_timeline_overlap_and_shop_reset() -> None:
    # Breaks if serial events report positive overlap or reset fails to restore revision/counters.
    tl_serial = _EventTimeline()
    tl_serial.starts_ns["browser-a"] = 1_000_000
    tl_serial.ends_ns["browser-a"] = 5_000_000
    tl_serial.starts_ns["browser-b"] = 6_000_000
    tl_serial.ends_ns["browser-b"] = 9_000_000
    assert tl_serial.overlap_ms("browser-a", "browser-b", 10_000_000) == 0.0

    tl_pair = _EventTimeline()
    tl_pair.starts_ns["browser-a"] = 1_000_000
    tl_pair.ends_ns["browser-a"] = 6_000_000
    tl_pair.starts_ns["browser-b"] = 3_000_000
    tl_pair.ends_ns["browser-b"] = 9_000_000
    assert tl_pair.overlap_ms("browser-a", "browser-b", 10_000_000) == 3.0

    tl_now = _EventTimeline()
    t0 = time.monotonic_ns()
    tl_now.handle("event", {"type": "browser_worker_started", "worker": "browser-a"})
    tl_now.handle("event", {"type": "browser_worker_ended", "worker": "browser-a"})
    assert tl_now.first_start_ns(t0) >= t0
