#!/usr/bin/env python3
"""Test-only helper entry point registering the catalog fixture profile for CU-30.

Lives under ``tests/fixtures/`` so no test fixture profile or reader is ever
packaged into ``src/deskagent/``.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from bench.apps.catalog import (  # noqa: E402
    CatalogReader,
    build_catalog_policy_profile,
    build_catalog_site_profile,
    format_minor,
    quote_offer,
)

from deskagent.contracts.types import Check, CheckOp, VerdictState  # noqa: E402
from deskagent.drivers.browser import BrowserReader  # noqa: E402
from deskagent.operator.browser_child import (  # noqa: E402
    BrowserChildFact,
    BrowserChildProfile,
    BrowserChildRegistry,
    BrowserFactSpec,
    FactExtractor,
    normalize_origin,
    run_stdio,
)
from deskagent.operator.browser_pair import BrowserSearchResult  # noqa: E402


def _make_catalog_extractor(shop_id: str) -> FactExtractor:
    def extract(
        readers: Mapping[str, BrowserReader],
        result: BrowserSearchResult,
        wanted: Sequence[BrowserFactSpec],
        origin: str,
    ) -> list[BrowserChildFact]:
        reader = readers.get("catalog_reader")
        if not isinstance(reader, CatalogReader):
            return []
        record = reader.last_record
        if record is None or record.status != "verified" or record.offer is None:
            return []
        if record.query != result.query or record.tab_id != result.tab_id:
            return []
        if normalize_origin(record.origin) != normalize_origin(origin):
            return []
        passing = [
            v
            for v in result.verdicts
            if v.state == VerdictState.PASS and v.check_id and v.evidence_ref
        ]
        if not passing:
            return []
        verdict = passing[0]
        offer = record.offer
        quote = quote_offer(shop_id, offer, status="verified")
        source = f"catalog:{shop_id}"
        available: dict[str, tuple[str, str]] = {
            "item_name": ("short_text", offer.name),
            "variant": ("short_text", offer.variant),
            "query": ("short_text", offer.query),
            "item_id": ("number", str(offer.item_id)),
            "revision": ("number", str(offer.catalog_revision)),
            "product_url": ("url", f"{normalize_origin(offer.origin) or origin}/"),
        }
        if offer.currency is not None:
            available["currency"] = ("short_text", offer.currency)
        if offer.price is not None:
            available["price"] = (
                "short_text",
                format_minor(offer.price.amount_minor, offer.price.currency),
            )
            available["price_minor"] = ("number", str(offer.price.amount_minor))
        if quote.total_minor is not None and quote.currency is not None:
            available["total"] = ("short_text", format_minor(quote.total_minor, quote.currency))
            available["total_minor"] = ("number", str(quote.total_minor))

        out: list[BrowserChildFact] = []
        for spec in wanted:
            entry = available.get(spec.name)
            if entry is None:
                continue
            ftype, value = entry
            if ftype != spec.type:
                continue
            out.append(
                BrowserChildFact(
                    name=spec.name,
                    type=ftype,
                    value=value,
                    source=source,
                    check_id=verdict.check_id,
                    evidence_ref=str(verdict.evidence_ref),
                    observed_ns=int(verdict.observed_ns),
                )
            )
        return out

    return extract


def build_catalog_registry(
    origin: str,
    *,
    shop_id: str = "shop-a",
    headless: bool = True,
    deadline_ms: int = 15_000,
) -> BrowserChildRegistry:
    registry = BrowserChildRegistry()
    profile = BrowserChildProfile(
        profile_id="catalog",
        site_profile=build_catalog_site_profile("catalog"),
        policy_profile=build_catalog_policy_profile("catalog"),
        checks=(
            Check(
                reader="catalog_reader",
                subject="catalog:search",
                field="offer",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ),
        readers_factory=lambda sid=shop_id: {"catalog_reader": CatalogReader(sid)},  # type: ignore[misc]
        extract_facts=_make_catalog_extractor(shop_id),
        query_role="textbox",
        query_label="Search catalog",
        search_role="button",
        search_label="Search",
        headless=headless,
        deadline_ms=deadline_ms,
    )
    registry.register(origin, profile)
    return registry


def main() -> int:
    parser = argparse.ArgumentParser(description="CU-30 test catalog browser child")
    parser.add_argument("--origin", required=True)
    parser.add_argument("--shop-id", default="shop-a")
    parser.add_argument("--headed", action="store_true")
    parser.add_argument("--deadline-ms", type=int, default=15_000)
    args = parser.parse_args()
    registry = build_catalog_registry(
        args.origin,
        shop_id=args.shop_id,
        headless=not args.headed,
        deadline_ms=args.deadline_ms,
    )
    return run_stdio(registry=registry)


if __name__ == "__main__":
    raise SystemExit(main())
