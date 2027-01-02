"""Bench-only independent catalog reader (CU-29).

Checks origin, tab, query, catalog revision, and that the rendered page agrees
with the shop's read-only ``/api/catalog`` endpoint.  Never trusts page text,
never logs page text, and returns typed ``CatalogOffer`` values.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from deskagent.contracts.errors import ContractError
from deskagent.contracts.types import Check, Verdict, VerdictState
from deskagent.drivers.browser.readers import ReadContext, check_id_for

from .money import (
    CatalogOffer,
    ShippingRule,
    clean_display_name,
    parse_price_minor,
    parse_shipping_fee,
)

__all__ = ["CatalogReadRecord", "CatalogReader"]

_EVIDENCE_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

_DOM_READ_SCRIPT = r"""() => {
  const queryEl = document.querySelector('input#query, input[name="query"]');
  const revEl = document.querySelector('#catalog-revision');
  const rows = [];
  for (const li of document.querySelectorAll('#results li')) {
    rows.push({
      id: li.dataset.itemId || '',
      item_key: li.dataset.itemKey || '',
      variant: li.dataset.variant || '',
      quantity: li.dataset.quantity || '',
      price_minor: li.dataset.priceMinor ?? '',
      currency: li.dataset.currency || '',
      shipping_raw: li.dataset.shippingRaw ?? '',
      free_from_minor: li.dataset.freeFromMinor ?? '',
      delivery_days: li.dataset.deliveryDays ?? '',
      blocked_regions: li.dataset.blockedRegions || '',
      revision: li.dataset.revision || '',
      query: li.dataset.query || '',
    });
  }
  return {
    query: queryEl ? String(queryEl.value) : null,
    revision: revEl ? String(revEl.dataset.revision || revEl.textContent || '') : null,
    rows,
  };
}"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _strict_int(value: Any) -> int | None:
    if type(value) is int and not isinstance(value, bool):
        return value
    return None


@dataclass(frozen=True)
class CatalogReadRecord:
    """Per-worker sanitized outcome captured by :class:`CatalogReader`."""

    shop: str
    status: str  # "verified" | "stale" | "failed"
    reason: str | None
    offer: CatalogOffer | None
    origin: str
    tab_id: str | None
    query: str
    catalog_revision: int | None
    read_at_ns: int


class CatalogReader:
    """Independent per-worker reader for one loopback catalog shop."""

    def __init__(self, shop_id: str) -> None:
        self.shop_id = shop_id
        self.records: list[CatalogReadRecord] = []

    @property
    def last_record(self) -> CatalogReadRecord | None:
        return self.records[-1] if self.records else None

    def clear_records(self) -> None:
        self.records.clear()

    def _record(
        self,
        *,
        status: str,
        reason: str | None,
        offer: CatalogOffer | None,
        origin: str,
        tab_id: str | None,
        query: str,
        catalog_revision: int | None,
        observed_ns: int,
        check_id: str,
        evidence_ref: str | None = None,
        verdict_state: VerdictState,
    ) -> Verdict:
        self.records.append(
            CatalogReadRecord(
                shop=self.shop_id,
                status=status,
                reason=reason,
                offer=offer,
                origin=origin,
                tab_id=tab_id,
                query=query,
                catalog_revision=catalog_revision,
                read_at_ns=observed_ns,
            )
        )
        return Verdict(
            state=verdict_state,
            check_id=check_id,
            evidence_ref=evidence_ref,
            observed_ns=observed_ns,
        )

    async def read(self, check: Check, context: ReadContext, deadline: int) -> Verdict:
        now = int(context.clock_ns())
        check_id = check_id_for(check)
        remaining_ms = max(0, (deadline - now) // 1_000_000)
        if remaining_ms <= 0:
            return self._record(
                status="failed",
                reason="timeout",
                offer=None,
                origin=context.origin,
                tab_id=None,
                query="",
                catalog_revision=None,
                observed_ns=now,
                check_id=check_id,
                verdict_state=VerdictState.UNKNOWN,
            )
        if check.subject != "catalog:search":
            return self._record(
                status="failed",
                reason="wrong_subject",
                offer=None,
                origin=context.origin,
                tab_id=None,
                query="",
                catalog_revision=None,
                observed_ns=now,
                check_id=check_id,
                verdict_state=VerdictState.UNKNOWN,
            )
        if check.field != "offer":
            raise ContractError("check field is not supported by catalog_reader")
        task = context.task
        if task is None:
            return self._record(
                status="failed",
                reason="missing_task",
                offer=None,
                origin=context.origin,
                tab_id=None,
                query="",
                catalog_revision=None,
                observed_ns=now,
                check_id=check_id,
                verdict_state=VerdictState.UNKNOWN,
            )
        query_slot = task.slots.get("query")
        if (
            query_slot is None
            or query_slot.kind.value != "text"
            or type(query_slot.value) is not str
            or not query_slot.value.strip()
        ):
            return self._record(
                status="failed",
                reason="invalid_query",
                offer=None,
                origin=context.origin,
                tab_id=None,
                query="",
                catalog_revision=None,
                observed_ns=now,
                check_id=check_id,
                verdict_state=VerdictState.UNKNOWN,
            )
        expected_query = query_slot.value

        # 1. Verify captured main-frame search evidence for this exact origin, tab, and query.
        snapshot = context.session.search_evidence_snapshot()
        if snapshot is None or snapshot.origin != context.origin:
            return self._record(
                status="stale",
                reason="origin_mismatch",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id if snapshot is not None else None,
                query=expected_query,
                catalog_revision=None,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        if snapshot.tab_id != context.session.tab_id:
            return self._record(
                status="stale",
                reason="tab_mismatch",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=None,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        records = tuple(
            r
            for r in snapshot.records
            if r.action_id == snapshot.action_id
            and r.context_id == snapshot.context_id
            and r.tab_id == snapshot.tab_id
            and r.origin == snapshot.origin
            and r.document_generation == snapshot.document_generation
            and r.method == "POST"
            and r.path == "/api/search"
        )
        if len(records) != 1:
            return self._record(
                status="stale",
                reason="missing_search_evidence",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=None,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        post = records[0]
        if (
            post.status_code != 200
            or post.kind != "ready"
            or post.request_query != expected_query
            or post.response_query != expected_query
            or post.revision is None
        ):
            return self._record(
                status="stale",
                reason="query_mismatch",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=post.revision,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )

        # 2. Fetch the shop's authoritative read-only data out-of-page.
        try:
            api_status, payload = await context.session.trusted_get_json(
                f"/api/catalog?query={quote(expected_query, safe='')}",
                timeout_ms=min(remaining_ms, 5000),
            )
        except Exception:
            return self._record(
                status="failed",
                reason="catalog_api_error",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=post.revision,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.UNKNOWN,
            )
        if api_status != 200 or not isinstance(payload, dict):
            return self._record(
                status="failed",
                reason="catalog_api_bad_response",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=post.revision,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.UNKNOWN,
            )
        api_rev = _strict_int(payload.get("revision"))
        api_shop = payload.get("shop")
        api_query = payload.get("query")
        api_results = payload.get("results")
        if api_shop != self.shop_id or api_query != expected_query or api_rev is None:
            return self._record(
                status="stale",
                reason="api_identity_mismatch",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        if api_rev != post.revision:
            return self._record(
                status="stale",
                reason="stale_revision",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        if (
            not isinstance(api_results, list)
            or len(api_results) != 1
            or not isinstance(api_results[0], dict)
        ):
            return self._record(
                status="failed",
                reason="no_unique_offer",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        item = api_results[0]
        item_id = _strict_int(item.get("id"))
        item_key = item.get("item_key")
        variant = item.get("variant")
        quantity = _strict_int(item.get("quantity"))
        # An unreadable shipping rule would change the total, so it refuses the offer.
        free_from = item.get("free_from_minor")
        delivery_days = item.get("delivery_days")
        raw_blocked: Any = item.get("blocked_regions")
        rule_valid = (
            all(
                value is None or ((number := _strict_int(value)) is not None and number >= 0)
                for value in (free_from, delivery_days)
            )
            and isinstance(raw_blocked, list)
            and all(isinstance(region, str) for region in raw_blocked)
        )
        if (
            not rule_valid
            or item_id is None
            or item_id <= 0
            or not isinstance(item_key, str)
            or not item_key
            or not isinstance(variant, str)
            or not variant
            or quantity is None
            or quantity <= 0
        ):
            return self._record(
                status="failed",
                reason="invalid_offer_data",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )

        # 3. Verify the rendered page matches the query, revision, and structured offer data.
        try:
            page = await context.session.ensure_page()
            dom = await asyncio.wait_for(
                page.evaluate(_DOM_READ_SCRIPT),
                timeout=max(0.05, min(remaining_ms, 5000) / 1000.0),
            )
        except Exception:
            return self._record(
                status="failed",
                reason="dom_read_error",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.UNKNOWN,
            )
        if not isinstance(dom, dict) or dom.get("query") != expected_query:
            return self._record(
                status="stale",
                reason="stale_page_query",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        if dom.get("revision") != str(api_rev):
            return self._record(
                status="stale",
                reason="stale_page_revision",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        dom_rows = dom.get("rows")
        if (
            not isinstance(dom_rows, list)
            or len(dom_rows) != 1
            or not isinstance(dom_rows[0], dict)
        ):
            return self._record(
                status="stale",
                reason="dom_row_mismatch",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )
        row = dom_rows[0]
        expected_price_str = "" if item.get("price_minor") is None else str(item.get("price_minor"))
        expected_ship_str = (
            "" if item.get("shipping_raw") is None else str(item.get("shipping_raw"))
        )
        if (
            row.get("id") != str(item_id)
            or row.get("item_key") != item_key
            or row.get("variant") != variant
            or row.get("quantity") != str(quantity)
            or row.get("price_minor") != expected_price_str
            or row.get("currency") != str(item.get("currency") or "")
            or row.get("shipping_raw") != expected_ship_str
            or row.get("free_from_minor") != ("" if free_from is None else str(free_from))
            or row.get("delivery_days") != ("" if delivery_days is None else str(delivery_days))
            or row.get("blocked_regions") != ",".join(raw_blocked)
            or row.get("revision") != str(api_rev)
            or row.get("query") != expected_query
        ):
            return self._record(
                status="stale",
                reason="dom_data_mismatch",
                offer=None,
                origin=context.origin,
                tab_id=snapshot.tab_id,
                query=expected_query,
                catalog_revision=api_rev,
                observed_ns=int(context.clock_ns()),
                check_id=check_id,
                verdict_state=VerdictState.FAIL,
            )

        # 4. Build typed offer from the authoritative API data (cleaned name only).
        observed_ns = time.monotonic_ns()
        raw_currency = item.get("currency")
        price, price_err = parse_price_minor(item.get("price_minor"), raw_currency)
        fee = parse_shipping_fee(item.get("shipping_raw"), raw_currency)
        offer = CatalogOffer(
            shop=self.shop_id,
            item_id=item_id,
            item_key=item_key,
            variant=variant,
            quantity=quantity,
            name=clean_display_name(item.get("name")),
            price=price,
            price_error=price_err,
            shipping_fee=fee,
            shipping_rule=ShippingRule(
                free_from_minor=free_from,
                latest_delivery_days=delivery_days,
                blocked_regions=tuple(raw_blocked),
            ),
            currency=price.currency
            if price is not None
            else (str(raw_currency).upper() if isinstance(raw_currency, str) else None),
            origin=context.origin,
            catalog_revision=api_rev,
            query=expected_query,
            read_at_ns=observed_ns,
            read_at_iso=_now_iso(),
            delivery_days=delivery_days,
        )
        candidate = f"catalog:{self.shop_id}:{item_id}:r{api_rev}"
        evidence_ref = candidate if _EVIDENCE_SAFE_RE.fullmatch(candidate) else None
        return self._record(
            status="verified",
            reason=None,
            offer=offer,
            origin=context.origin,
            tab_id=snapshot.tab_id,
            query=expected_query,
            catalog_revision=api_rev,
            observed_ns=int(context.clock_ns()),
            check_id=check_id,
            evidence_ref=evidence_ref,
            verdict_state=VerdictState.PASS,
        )
