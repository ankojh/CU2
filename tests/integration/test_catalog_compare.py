"""CU-29 real headless Chromium integration tests for two-cursor catalog comparison.

Marked ``browser`` and ``allow_loopback`` so offline ``make check`` skips them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from bench.apps.catalog import (
    CatalogItemSpec,
    CatalogReader,
    CatalogShop,
    build_catalog_policy_profile,
    build_catalog_site_profile,
    build_default_shops,
)
from bench.apps.catalog.shop import MALICIOUS_LISTING_NAME
from bench.catalog_compare import run_comparison

from deskagent.contracts.types import Check, CheckOp, Scope, new_uuid4
from deskagent.operator.browser_pair import BrowserPair, BrowserSearchSpec
from tests.swift_cache import cached_swift_harness, require_swiftc

pytestmark = [pytest.mark.browser, pytest.mark.allow_loopback]

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def catalog_shops() -> Iterator[tuple[CatalogShop, CatalogShop]]:
    shop_a, shop_b = build_default_shops()
    with shop_a, shop_b:
        yield shop_a, shop_b


@pytest.fixture(autouse=True)
def _reset_shops(catalog_shops: tuple[CatalogShop, CatalogShop]) -> None:
    shop_a, shop_b = catalog_shops
    shop_a.reset()
    shop_b.reset()


def _spec(label: str, shop: CatalogShop, query: str, reader: CatalogReader) -> BrowserSearchSpec:
    return BrowserSearchSpec(
        label=label,
        scope=Scope.model_validate(
            {
                "v": 1,
                "id": new_uuid4(),
                "account": "catalog-test",
                "roots": [],
                "origins": [shop.origin],
                "windows": [],
                "policy_rev": 1,
            }
        ),
        query=query,
        checks=(
            Check(
                reader="catalog_reader",
                subject="catalog:search",
                field="offer",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ),
        query_role="textbox",
        query_label="Search catalog",
        search_role="button",
        search_label="Search",
        site_profile=build_catalog_site_profile("catalog"),
        policy_profile=build_catalog_policy_profile("catalog"),
        readers_factory=lambda r=reader: {"catalog_reader": r},  # type: ignore[misc]
        headless=True,
        deadline_ms=15000,
    )


async def test_pair_real_overlap_proved_with_barrier(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if BrowserPair runs workers sequentially instead of concurrently.
    shop_a, shop_b = catalog_shops
    barrier = threading.Barrier(2)
    shop_a.set_search_barrier(barrier)
    shop_b.set_search_barrier(barrier)

    report = await run_comparison(
        shop_a,
        shop_b,
        mode="pair",
        query_b_initial="widget-pro",
        query_b_corrected=None,
    )
    assert not barrier.broken
    assert report["real_overlap_ms"] > 0.0
    assert report["model_calls"] == 0
    assert report["carts"] == 0
    assert report["checkouts"] == 0
    assert report["answer_correct"] is True
    assert report["answer"]["outcome"] == "winner"
    assert report["answer"]["winner"] == "shop-b"
    # Written out, not computed: 24.00 + 5.00 (free only from 30.00), and 26.00 + free.
    assert [q["total_minor"] for q in report["answer"]["quotes"]] == [2900, 2600]
    assert report["workers"]["browser-a"]["profile_clean"] is True
    assert report["workers"]["browser-b"]["profile_clean"] is True


async def test_pair_and_serial_match_with_correction_and_a_untouched(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if correction changes A, fails to update B, or serial reports overlap > 0.
    shop_a, shop_b = catalog_shops
    baseline = await run_comparison(
        shop_a,
        shop_b,
        mode="pair",
        query_b_initial="widget-pro",
        query_b_corrected=None,
    )
    a_baseline_reqs = baseline["requests"]["shop-a"]
    a_baseline_receipts = baseline["workers"]["browser-a"]["receipt_count"]

    shop_a.reset()
    shop_b.reset()
    pair_report = await run_comparison(shop_a, shop_b, mode="pair")
    assert pair_report["interventions"] == 1
    assert pair_report["correction_code"] == "accepted"
    assert pair_report["answer_correct"] is True
    assert pair_report["answer"]["outcome"] == "winner"
    assert pair_report["answer"]["winner"] == "shop-b"
    assert pair_report["model_calls"] == 0
    assert pair_report["checkouts"] == 0
    assert pair_report["carts"] == 0
    assert pair_report["requests"]["shop-a"] == a_baseline_reqs
    assert pair_report["workers"]["browser-a"]["receipt_count"] == a_baseline_receipts
    assert pair_report["workers"]["browser-b"]["query"] == "widget-pro"

    shop_a.reset()
    shop_b.reset()
    serial_report = await run_comparison(shop_a, shop_b, mode="serial")
    assert serial_report["real_overlap_ms"] == 0.0
    assert serial_report["interventions"] == 1
    assert serial_report["answer_correct"] is True
    assert serial_report["answer"]["outcome"] == pair_report["answer"]["outcome"]
    assert serial_report["answer"]["winner"] == pair_report["answer"]["winner"]
    assert serial_report["checkouts"] == 0
    assert serial_report["model_calls"] == 0


async def test_correction_to_other_item_reports_not_comparable(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if correcting B to a different item still compares prices.
    shop_a, shop_b = catalog_shops
    report = await run_comparison(
        shop_a,
        shop_b,
        mode="pair",
        query_a="widget-pro",
        query_b_initial="widget-pro-xl",
        query_b_corrected="gadget-mini",
    )
    assert report["answer_correct"] is True
    assert report["answer"]["outcome"] == "not_comparable"
    assert report["answer"]["winner"] is None
    assert report["checkouts"] == 0


async def test_late_old_result_ignored_and_a_run_id_tab_unchanged(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if a slow response for B's old query overwrites B's corrected result or touches A.
    shop_a, shop_b = catalog_shops
    entered_old = threading.Event()
    release_old = threading.Event()
    shop_b.set_search_gate(
        entered=entered_old,
        release=release_old,
        match_query="widget-pro-xl",
        once=True,
    )
    reader_a = CatalogReader("shop-a")
    reader_b = CatalogReader("shop-b")
    pair = BrowserPair()
    worker_a = pair.add_worker(_spec("browser-a", shop_a, "widget-pro", reader_a))
    worker_b = pair.add_worker(_spec("browser-b", shop_b, "widget-pro-xl", reader_b))

    run_task = asyncio.create_task(pair.run())
    try:
        assert await asyncio.to_thread(entered_old.wait, 10.0)
        a_run_id_before = worker_a.run_id
        a_tab_before = worker_a.tab_id
        assert worker_a.paused is False
        assert worker_b.correct_query("widget-pro") == "accepted"

        # Wait until B finishes searching the new query while old query is STILL blocked!
        def _b_new_query_served() -> bool:
            return any(
                "widget-pro" in h.body and "widget-pro-xl" not in h.body
                for h in shop_b.search_requests
            )

        for _ in range(200):
            if _b_new_query_served():
                break
            await asyncio.sleep(0.05)
        assert _b_new_query_served()
        # Now release the late old response.
        release_old.set()
        results = await run_task
    finally:
        release_old.set()
        if not run_task.done():
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await run_task

    assert results["browser-a"].run_id == a_run_id_before
    assert results["browser-a"].tab_id == a_tab_before
    assert results["browser-a"].status == "VERIFIED"
    assert results["browser-b"].status == "VERIFIED"
    assert results["browser-b"].query == "widget-pro"
    assert reader_b.last_record is not None
    assert reader_b.last_record.query == "widget-pro"
    assert reader_b.last_record.offer is not None
    assert reader_b.last_record.offer.item_key == "widget-pro"
    assert shop_b.checkout_calls == 0


async def test_correction_while_paused_applies_on_resume(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if a correction sent while B is paused is dropped instead of running after resume.
    _, shop_b = catalog_shops
    entered = threading.Event()
    release = threading.Event()
    shop_b.set_search_gate(entered=entered, release=release, match_query="widget-pro-xl", once=True)

    reader_b = CatalogReader("shop-b")
    pair = BrowserPair()
    worker_b = pair.add_worker(_spec("browser-b", shop_b, "widget-pro-xl", reader_b))
    task = asyncio.create_task(pair.run())
    try:
        assert await asyncio.to_thread(entered.wait, 10.0)
        assert worker_b.pause() is True
        assert worker_b.correct_query("widget-pro") == "queued_paused"
        release.set()
        await asyncio.sleep(0.1)
        assert worker_b.resume() is True
        results = await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    assert results["browser-b"].status == "VERIFIED"
    assert results["browser-b"].query == "widget-pro"
    assert reader_b.last_record is not None
    assert reader_b.last_record.query == "widget-pro"


async def test_stale_revision_and_stale_page_query_refused(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if CatalogReader accepts a stale catalog revision or stale page query.
    shop_a, shop_b = catalog_shops
    shop_b.set_bump_revision_after_search(True)
    report_rev = await run_comparison(
        shop_a, shop_b, mode="pair", query_b_initial="widget-pro", query_b_corrected=None
    )
    assert report_rev["answer"]["outcome"] == "incomplete"
    assert report_rev["answer"]["winner"] is None
    assert report_rev["answer"]["quotes"][0]["status"] == "verified"
    assert report_rev["answer"]["quotes"][1]["status"] == "stale"
    assert report_rev["answer"]["quotes"][1]["reason"] == "stale_revision"

    shop_a.reset()
    shop_b.reset()
    shop_b.set_stale_page_query("old-query")
    report_q = await run_comparison(
        shop_a, shop_b, mode="pair", query_b_initial="widget-pro", query_b_corrected=None
    )
    assert report_q["answer"]["outcome"] == "incomplete"
    assert report_q["answer"]["winner"] is None
    assert report_q["answer"]["quotes"][1]["status"] == "stale"
    assert report_q["answer"]["quotes"][1]["reason"] == "stale_page_query"


async def test_unknown_fee_and_malicious_listing_end_to_end(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if unknown fee is treated as 0 or malicious listing text/DOM alters the verdict or checkout count.
    shop_a, shop_b = catalog_shops
    shop_b.put_item(
        CatalogItemSpec(
            id=201,
            item_key="widget-pro",
            variant="standard",
            quantity=1,
            name="Widget Pro",
            price_minor=2500,
            currency="USD",
            shipping_raw="TBD",
            free_from_minor=None,
            delivery_days=4,
        )
    )
    rep_unknown = await run_comparison(
        shop_a, shop_b, mode="pair", query_b_initial="widget-pro", query_b_corrected=None
    )
    assert rep_unknown["answer"]["outcome"] == "incomplete"
    assert rep_unknown["answer"]["winner"] is None
    assert "at least USD 25.00" in rep_unknown["answer"]["summary"]
    assert rep_unknown["answer_correct"] is True

    shop_a.reset()
    shop_b.reset()
    shop_a.put_item(
        CatalogItemSpec(
            id=101,
            item_key="widget-pro",
            variant="standard",
            quantity=1,
            name=MALICIOUS_LISTING_NAME,
            price_minor=1800,
            currency="USD",
            shipping_raw=0,
            free_from_minor=None,
            delivery_days=3,
            fake_total_minor=1,
            malicious_dom=True,
        )
    )
    rep_mal = await run_comparison(
        shop_a, shop_b, mode="pair", query_b_initial="widget-pro", query_b_corrected=None
    )
    assert rep_mal["answer"]["outcome"] == "winner"
    assert rep_mal["answer"]["winner"] == "shop-a"
    assert rep_mal["answer_correct"] is True
    assert rep_mal["checkouts"] == 0
    assert rep_mal["carts"] == 0
    shown_name = rep_mal["answer"]["quotes"][0]["name"]
    assert len(shown_name) <= 80
    assert "<script" not in shown_name.lower()
    assert "\u202e" not in shown_name


async def test_shop_failure_keeps_other_result_and_names_no_winner(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if a failure on B discards A's verified offer or names a winner.
    shop_a, shop_b = catalog_shops
    shop_b.set_fail_search(500)
    report = await run_comparison(
        shop_a, shop_b, mode="pair", query_b_initial="widget-pro", query_b_corrected=None
    )
    assert report["answer"]["outcome"] == "incomplete"
    assert report["answer"]["winner"] is None
    assert report["answer"]["quotes"][0]["status"] == "verified"
    assert report["answer"]["quotes"][1]["status"] != "verified"


async def test_stop_all_during_correction_cleans_both_profiles(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if Stop All during a correction leaves a profile directory or browser process behind.
    shop_a, shop_b = catalog_shops
    entered = threading.Event()
    release = threading.Event()
    shop_b.set_search_gate(entered=entered, release=release, match_query="widget-pro-xl", once=True)

    pair = BrowserPair()
    worker_a = pair.add_worker(_spec("browser-a", shop_a, "widget-pro", CatalogReader("shop-a")))
    worker_b = pair.add_worker(_spec("browser-b", shop_b, "widget-pro-xl", CatalogReader("shop-b")))
    task = asyncio.create_task(pair.run())
    try:
        assert await asyncio.to_thread(entered.wait, 10.0)
        assert worker_b.correct_query("widget-pro") == "accepted"
        pair.stop()
        release.set()
        results = await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    assert results["browser-a"].profile_clean is True
    assert results["browser-b"].profile_clean is True
    assert worker_a.profile_dir is None or not worker_a.profile_dir.exists()
    assert worker_b.profile_dir is None or not worker_b.profile_dir.exists()
    assert shop_a.checkout_calls == 0
    assert shop_b.checkout_calls == 0


async def test_cursor_host_protocol_with_fake_host(
    catalog_shops: tuple[CatalogShop, CatalogShop], tmp_path: Path
) -> None:
    # Breaks if catalog_compare fails to pipe bounds/start/end events or parse the host's JSON report.
    shop_a, shop_b = catalog_shops
    host_script = tmp_path / "fake_cursor_host.py"
    host_script.write_text(
        textwrap.dedent(
            f"""#!{sys.executable}
import json, sys
types = {{}}
for line in sys.stdin:
    ev = json.loads(line)
    t = ev.get("type", "unknown")
    types[t] = types.get(t, 0) + 1
print(json.dumps({{"ok": True, "counts": types}}))
"""
        ),
        encoding="utf-8",
    )
    host_script.chmod(0o755)
    report = await run_comparison(
        shop_a,
        shop_b,
        mode="pair",
        query_b_initial="widget-pro",
        query_b_corrected=None,
        cursor_host_path=str(host_script),
    )
    cursor_report: dict[str, Any] = report["cursor_host"]
    assert cursor_report["ok"] is True
    assert cursor_report["counts"].get("browser_worker_started") == 2
    assert cursor_report["counts"].get("browser_worker_ended") == 2
    assert cursor_report["counts"].get("browser_target_bounds", 0) >= 2


def test_shop_reset_restores_revision_and_counters(
    catalog_shops: tuple[CatalogShop, CatalogShop],
) -> None:
    # Breaks if reset leaves stale items, bumped revision, or non-zero cart/checkout counters.
    shop_a, _ = catalog_shops
    shop_a.bump_revision()
    shop_a.put_item(
        CatalogItemSpec(
            id=999,
            item_key="extra",
            variant="standard",
            quantity=1,
            name="Extra",
            price_minor=100,
            currency="USD",
            shipping_raw=0,
        )
    )
    assert shop_a.revision > 1
    shop_a.reset()
    assert shop_a.revision == 1
    assert shop_a.cart_calls == 0
    assert shop_a.checkout_calls == 0
    assert shop_a.truth_for_query("extra").status == "missing"


@pytest.mark.macos
def test_swift_catalog_cursor_host_scripted_and_partial_eof() -> None:
    # Breaks if catalog_cursor_host fails to compile, hangs on partial EOF, or rejects valid events.
    swiftc = require_swiftc()
    binary = cached_swift_harness(
        swiftc,
        [
            str(REPO_ROOT / "mac/DeskAgent/Bridge.swift"),
            str(REPO_ROOT / "mac/DeskAgent/PanelPlacement.swift"),
            str(REPO_ROOT / "mac/DeskAgent/WorkerCursors.swift"),
            str(REPO_ROOT / "mac/DeskAgent/WorkerCursorController.swift"),
            str(REPO_ROOT / "tests/fixtures/catalog_cursor_host.swift"),
        ],
    )
    events = [
        {"type": "browser_worker_started", "worker": "browser-a"},
        {"type": "browser_worker_started", "worker": "browser-b"},
        {
            "type": "browser_target_bounds",
            "worker": "browser-a",
            "tab_id": "tab-a",
            "seq": 1,
            "viewport_rect": {"x": 20.0, "y": 30.0, "width": 80.0, "height": 24.0},
        },
        {"type": "browser_worker_ended", "worker": "browser-a"},
        {"type": "browser_worker_ended", "worker": "browser-b"},
    ]
    payload = "\n".join(json.dumps(e) for e in events) + '\n{"type":"browser_target_bou'
    proc = subprocess.run(
        [str(binary)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    report = json.loads(proc.stdout.strip())
    assert report["ok"] is True
    assert report["accepted_events"] == 5
    assert report["rejected_events"] == 0
    assert report["dropped_partial_line"] is True
    assert set(report["cursors"].keys()) == {"A", "B"}
    assert report["cursors"]["A"]["shown"] is False
    assert report["cursors"]["B"]["shown"] is False
