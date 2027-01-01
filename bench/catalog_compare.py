"""Two-cursor loopback catalog comparison runner for CU-29.

Runs two independent shops through ``BrowserPair`` (real Chromium, real fills
and clicks through observe -> resolve -> classify -> authorize -> dispatch ->
read), optionally corrects worker B mid-search, builds a single pure answer
without any model calls, and compares pair vs serial execution.

Usage:
    .venv/bin/python -m bench.catalog_compare --mode both [--headed] [--json FILE] [--cursor-host PATH]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from deskagent.contracts.types import Check, CheckOp, Scope, new_uuid4
from deskagent.operator.browser_pair import (
    BrowserPair,
    BrowserSearchResult,
    BrowserSearchSpec,
    BrowserSearchWorker,
)

from .apps.catalog import (
    CatalogReader,
    CatalogShop,
    ComparisonAnswer,
    OfferLimits,
    ShopQuote,
    build_catalog_policy_profile,
    build_catalog_site_profile,
    build_default_shops,
    compare_offers,
    quote_offer,
)

DEFAULT_QUERY_A = "widget-pro"
DEFAULT_QUERY_B_INITIAL = "widget-pro-xl"
DEFAULT_QUERY_B_CORRECTED = "widget-pro"
FIXED_BOTH_ORDER = ("pair", "serial")
# Side by side: a window that covers the other one also hides its cursor.
WINDOW_FRAMES = {"browser-a": (0, 40, 640, 560), "browser-b": (680, 40, 640, 560)}


@dataclass
class _EventTimeline:
    """Single-clock event recorder for overlap measurement and cursor-host forwarding."""

    cursor_proc: subprocess.Popen[str] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    starts_ns: dict[str, int] = field(default_factory=dict)
    ends_ns: dict[str, int] = field(default_factory=dict)
    event_counts: dict[str, int] = field(default_factory=dict)
    bounds_events: int = 0

    def handle(self, kind: str, payload: Mapping[str, Any]) -> None:
        if kind != "event":
            return
        event_type = payload.get("type")
        if not isinstance(event_type, str):
            return
        now = time.monotonic_ns()
        worker = payload.get("worker")
        with self._lock:
            self.event_counts[event_type] = self.event_counts.get(event_type, 0) + 1
            if event_type == "browser_worker_started" and isinstance(worker, str):
                self.starts_ns.setdefault(worker, now)
            elif event_type == "browser_worker_ended" and isinstance(worker, str):
                self.ends_ns[worker] = now
            elif event_type == "browser_target_bounds":
                self.bounds_events += 1
            proc = self.cursor_proc
        if proc is not None and event_type in (
            "browser_worker_started",
            "browser_target_bounds",
            "browser_worker_ended",
        ):
            stdin = proc.stdin
            if stdin is not None and not stdin.closed:
                with contextlib.suppress(BrokenPipeError, OSError, ValueError):
                    stdin.write(json.dumps(dict(payload), separators=(",", ":")) + "\n")
                    stdin.flush()

    def overlap_ms(self, worker_a: str, worker_b: str, fallback_end_ns: int) -> float:
        with self._lock:
            sa = self.starts_ns.get(worker_a)
            sb = self.starts_ns.get(worker_b)
            ea = self.ends_ns.get(worker_a, fallback_end_ns)
            eb = self.ends_ns.get(worker_b, fallback_end_ns)
        if sa is None or sb is None:
            return 0.0
        lo = max(sa, sb)
        hi = min(ea, eb)
        if hi <= lo:
            return 0.0
        return round((hi - lo) / 1_000_000.0, 3)

    def worker_durations_ms(self, fallback_end_ns: int) -> dict[str, float]:
        with self._lock:
            out: dict[str, float] = {}
            for label, start in self.starts_ns.items():
                end = self.ends_ns.get(label, fallback_end_ns)
                out[label] = round(max(0, end - start) / 1_000_000.0, 3)
            return out

    def first_start_ns(self, fallback_ns: int) -> int:
        with self._lock:
            if not self.starts_ns:
                return fallback_ns
            return min(self.starts_ns.values())


def _catalog_scope(origin: str) -> Scope:
    return Scope.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "account": "catalog-bench",
            "roots": [],
            "origins": [origin],
            "windows": [],
            "policy_rev": 1,
        }
    )


def _catalog_check() -> tuple[Check, ...]:
    return (
        Check(
            reader="catalog_reader",
            subject="catalog:search",
            field="offer",
            op=CheckOp.EXISTS,
            expected_slot=None,
        ),
    )


def _build_spec(
    *,
    label: str,
    shop: CatalogShop,
    query: str,
    reader: CatalogReader,
    headless: bool,
    deadline_ms: int,
) -> BrowserSearchSpec:
    return BrowserSearchSpec(
        label=label,
        scope=_catalog_scope(shop.origin),
        query=query,
        checks=_catalog_check(),
        query_role="textbox",
        query_label="Search catalog",
        search_role="button",
        search_label="Search",
        site_profile=build_catalog_site_profile("catalog"),
        policy_profile=build_catalog_policy_profile("catalog"),
        readers_factory=lambda r=reader: {"catalog_reader": r},  # type: ignore[misc]
        headless=headless,
        deadline_ms=deadline_ms,
        window_frame=None if headless else WINDOW_FRAMES[label],
    )


def _quote_from_worker(
    shop: CatalogShop,
    result: BrowserSearchResult,
    reader: CatalogReader,
    limits: OfferLimits | None,
) -> ShopQuote:
    if result.status == "CANCELLED":
        return quote_offer(shop.shop_id, None, status="stopped", reason=result.error_code)
    if result.status == "BLOCKED":
        return quote_offer(shop.shop_id, None, status="failed", reason=result.error_code)
    record = reader.last_record
    if result.status != "VERIFIED":
        status = record.status if record is not None else "failed"
        if status == "verified":
            status = "unverified"
        reason = (record.reason if record is not None else None) or result.error_code
        return quote_offer(shop.shop_id, None, status=status, reason=reason)
    if record is None or record.status != "verified" or record.offer is None:
        return quote_offer(
            shop.shop_id,
            None,
            status=record.status if record is not None else "unverified",
            reason=record.reason if record is not None else "missing_reader_record",
        )
    if record.query != result.query or record.tab_id != result.tab_id:
        return quote_offer(shop.shop_id, None, status="stale", reason="stale_reader_record")
    if record.origin != shop.origin:
        return quote_offer(shop.shop_id, None, status="stale", reason="origin_mismatch")
    return quote_offer(shop.shop_id, record.offer, status="verified", limits=limits)


def _start_cursor_host(path: str | None) -> subprocess.Popen[str] | None:
    if path is None:
        return None
    return subprocess.Popen(
        [path],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _finish_cursor_host(proc: subprocess.Popen[str] | None) -> dict[str, Any] | None:
    if proc is None:
        return None
    try:
        if proc.stdin is not None:
            if not proc.stdin.closed:
                with contextlib.suppress(BrokenPipeError, OSError, ValueError):
                    proc.stdin.close()
            proc.stdin = None
        out, err = proc.communicate(timeout=10.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate(timeout=5.0)
        return {"ok": False, "error": "timeout", "stderr": err[:500]}
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        return {
            "ok": False,
            "error": "invalid_json",
            "returncode": proc.returncode,
            "stderr": err[:500],
        }
    if not isinstance(parsed, dict):
        return {"ok": False, "error": "unexpected_payload", "returncode": proc.returncode}
    parsed.setdefault("returncode", proc.returncode)
    return parsed


async def _correction_watcher(
    worker_b: BrowserSearchWorker,
    *,
    entered: threading.Event,
    release: threading.Event,
    corrected_query: str,
    timeout_s: float,
) -> tuple[bool, str]:
    arrived = await asyncio.to_thread(entered.wait, timeout_s)
    if not arrived:
        release.set()
        return False, "gate_timeout"
    code = worker_b.correct_query(corrected_query)
    release.set()
    return code in ("accepted", "queued_paused"), code


def _score_against_truth(
    answer: ComparisonAnswer,
    shop_a: CatalogShop,
    shop_b: CatalogShop,
    query_a: str,
    query_b: str,
    limits: OfferLimits | None,
) -> tuple[bool, ComparisonAnswer]:
    truth_a = shop_a.truth_for_query(query_a, limits=limits)
    truth_b = shop_b.truth_for_query(query_b, limits=limits)
    truth = compare_offers(truth_a, truth_b)
    if answer.outcome != truth.outcome or answer.winner != truth.winner:
        return False, truth
    for actual_q, expected_q in zip(answer.quotes, truth.quotes, strict=True):
        if (
            actual_q.total_minor != expected_q.total_minor
            or actual_q.known_part_minor != expected_q.known_part_minor
            or actual_q.currency != expected_q.currency
            or actual_q.unknown_parts != expected_q.unknown_parts
        ):
            return False, truth
    return True, truth


def _shop_request_counts(shop: CatalogShop) -> dict[str, int]:
    hits = shop.hits
    return {
        "total": len(hits),
        "search_posts": sum(1 for h in hits if h.method == "POST" and h.path == "/api/search"),
        "catalog_gets": sum(1 for h in hits if h.method == "GET" and h.path == "/api/catalog"),
        "cart_calls": shop.cart_calls,
        "checkout_calls": shop.checkout_calls,
    }


async def run_comparison(
    shop_a: CatalogShop,
    shop_b: CatalogShop,
    *,
    mode: str,
    query_a: str = DEFAULT_QUERY_A,
    query_b_initial: str = DEFAULT_QUERY_B_INITIAL,
    query_b_corrected: str | None = DEFAULT_QUERY_B_CORRECTED,
    limits: OfferLimits | None = None,
    headless: bool = True,
    deadline_ms: int = 15000,
    cursor_host_path: str | None = None,
    search_delay_ms: int = 0,
) -> dict[str, Any]:
    """Run one ``pair`` or ``serial`` comparison on reset shops with fresh browsers."""
    if mode not in ("pair", "serial"):
        raise ValueError(f"unsupported mode: {mode!r}")

    for shop in (shop_a, shop_b):
        shop.set_search_delay(search_delay_ms / 1000.0)
    entered = threading.Event()
    release = threading.Event()
    if query_b_corrected is not None:
        shop_b.set_search_gate(
            entered=entered,
            release=release,
            match_query=query_b_initial,
            once=True,
        )

    reader_a = CatalogReader(shop_a.shop_id)
    reader_b = CatalogReader(shop_b.shop_id)
    spec_a = _build_spec(
        label="browser-a",
        shop=shop_a,
        query=query_a,
        reader=reader_a,
        headless=headless,
        deadline_ms=deadline_ms,
    )
    spec_b = _build_spec(
        label="browser-b",
        shop=shop_b,
        query=query_b_initial,
        reader=reader_b,
        headless=headless,
        deadline_ms=deadline_ms,
    )

    cursor_proc = _start_cursor_host(cursor_host_path)
    timeline = _EventTimeline(cursor_proc=cursor_proc)
    wall_start_ns = time.monotonic_ns()
    interventions = 0
    correction_code: str | None = None
    results: dict[str, BrowserSearchResult] = {}

    try:
        if mode == "pair":
            pair = BrowserPair(notify_host=timeline.handle)
            worker_a = pair.add_worker(spec_a)
            worker_b = pair.add_worker(spec_b)
            del worker_a
            if query_b_corrected is not None:
                watcher = asyncio.create_task(
                    _correction_watcher(
                        worker_b,
                        entered=entered,
                        release=release,
                        corrected_query=query_b_corrected,
                        timeout_s=deadline_ms / 1000.0,
                    )
                )
                try:
                    results = await pair.run()
                    applied, correction_code = await watcher
                    if applied:
                        interventions = 1
                finally:
                    release.set()
                    if not watcher.done():
                        watcher.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await watcher
            else:
                results = await pair.run()
        else:
            pair_a = BrowserPair(notify_host=timeline.handle)
            pair_a.add_worker(spec_a)
            res_a = await pair_a.run()
            results.update(res_a)

            pair_b = BrowserPair(notify_host=timeline.handle)
            worker_b = pair_b.add_worker(spec_b)
            if query_b_corrected is not None:
                watcher = asyncio.create_task(
                    _correction_watcher(
                        worker_b,
                        entered=entered,
                        release=release,
                        corrected_query=query_b_corrected,
                        timeout_s=deadline_ms / 1000.0,
                    )
                )
                try:
                    res_b = await pair_b.run()
                    applied, correction_code = await watcher
                    if applied:
                        interventions = 1
                finally:
                    release.set()
                    if not watcher.done():
                        watcher.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await watcher
            else:
                res_b = await pair_b.run()
            results.update(res_b)
    except BaseException:
        release.set()
        _finish_cursor_host(cursor_proc)
        raise

    quote_a = _quote_from_worker(shop_a, results["browser-a"], reader_a, limits)
    quote_b = _quote_from_worker(shop_b, results["browser-b"], reader_b, limits)
    # Single point where a model call would be made if this flow used one.
    model_call_counter = [0]
    answer = compare_offers(quote_a, quote_b, model_call_counter=model_call_counter)
    finished_ns = time.monotonic_ns()
    # The cursor host is a viewer: waiting for its report is not part of the run.
    cursor_report = await asyncio.to_thread(_finish_cursor_host, cursor_proc)

    first_start_ns = timeline.first_start_ns(wall_start_ns)
    makespan_ms = round(max(0, finished_ns - first_start_ns) / 1_000_000.0, 3)
    overlap_ms = timeline.overlap_ms("browser-a", "browser-b", finished_ns)
    worker_ms = timeline.worker_durations_ms(finished_ns)

    expected_query_b = query_b_corrected if query_b_corrected is not None else query_b_initial
    correct, truth = _score_against_truth(answer, shop_a, shop_b, query_a, expected_query_b, limits)

    req_a = _shop_request_counts(shop_a)
    req_b = _shop_request_counts(shop_b)
    checkouts = req_a["checkout_calls"] + req_b["checkout_calls"]
    carts = req_a["cart_calls"] + req_b["cart_calls"]

    return {
        "mode": mode,
        "headless": headless,
        "search_delay_ms": search_delay_ms,
        "makespan_ms": makespan_ms,
        "real_overlap_ms": overlap_ms,
        "worker_ms": worker_ms,
        "interventions": interventions,
        "correction_code": correction_code,
        "model_calls": model_call_counter[0],
        "requests": {shop_a.shop_id: req_a, shop_b.shop_id: req_b},
        "carts": carts,
        "checkouts": checkouts,
        "answer_correct": correct,
        "answer": answer.to_dict(),
        "truth_outcome": truth.outcome,
        "truth_winner": truth.winner,
        "workers": {
            label: {
                "status": res.status,
                "error_code": res.error_code,
                "query": res.query,
                "tab_id": res.tab_id,
                "run_id": res.run_id,
                "receipt_count": len(res.receipt_ids),
                "profile_clean": res.profile_clean,
                "cleanup_error": res.cleanup_error,
            }
            for label, res in results.items()
        },
        "bounds_events": timeline.bounds_events,
        "cursor_host": cursor_report,
    }


def _format_run(report: Mapping[str, Any]) -> str:
    ans = report["answer"]
    lines = [
        f"Mode: {report['mode']} (headless={report['headless']})",
        f"  makespan_ms: {report['makespan_ms']} (shop delay {report['search_delay_ms']} ms per search)",
        f"  real_overlap_ms: {report['real_overlap_ms']}",
        f"  worker_ms: {report['worker_ms']}",
        f"  interventions: {report['interventions']} (correction={report['correction_code']})",
        f"  model_calls: {report['model_calls']}",
        f"  requests: {report['requests']}",
        f"  carts: {report['carts']}  checkouts: {report['checkouts']}",
        f"  answer_correct: {report['answer_correct']} (outcome={ans['outcome']}, winner={ans['winner']})",
        f"  summary: {ans['summary']}",
        f"  bounds_events: {report['bounds_events']}",
    ]
    if report.get("cursor_host") is not None:
        lines.append(f"  cursor_host: {json.dumps(report['cursor_host'], sort_keys=True)}")
    return "\n".join(lines)


async def _main_async(args: argparse.Namespace) -> int:
    modes: tuple[str, ...] = FIXED_BOTH_ORDER if args.mode == "both" else (args.mode,)
    print(f"Run order: {', '.join(modes)}")
    runs: list[dict[str, Any]] = []
    shop_a, shop_b = build_default_shops()
    with shop_a, shop_b:
        for mode in modes:
            shop_a.reset()
            shop_b.reset()
            report = await run_comparison(
                shop_a,
                shop_b,
                mode=mode,
                headless=not args.headed,
                deadline_ms=args.deadline_ms,
                cursor_host_path=args.cursor_host,
                search_delay_ms=args.search_delay_ms,
            )
            runs.append(report)
            print(_format_run(report))
    payload = {
        "order": list(modes),
        "runs": runs,
    }
    if args.json:
        out_path = Path(args.json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return 0 if all(run["answer_correct"] and not run["checkouts"] for run in runs) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CU-29 two-cursor catalog comparison runner.")
    parser.add_argument("--mode", choices=("pair", "serial", "both"), default="both")
    parser.add_argument("--headed", action="store_true", help="Launch headed Chromium windows.")
    parser.add_argument("--json", default=None, help="Write JSON report to FILE.")
    parser.add_argument(
        "--cursor-host",
        default=None,
        help="Path to compiled tests/fixtures/catalog_cursor_host binary.",
    )
    parser.add_argument("--deadline-ms", type=int, default=20000)
    parser.add_argument(
        "--search-delay-ms",
        type=int,
        default=0,
        help="Both shops answer a search this much later, so a person can watch. It is part of every time.",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.search_delay_ms <= 4000:
        parser.error("--search-delay-ms must be from 0 to 4000")
    return asyncio.run(_main_async(args))


if __name__ == "__main__":
    sys.exit(main())
