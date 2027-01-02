"""CU-24 real-Chromium acceptance tests for isolated two-worker browser searches.

Uses loopback-only fixture servers and fresh sandboxed Chromium instances.
Marked ``browser`` and ``allow_loopback`` so default offline ``make check``
remains unaffected.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest

from deskagent.contracts.types import Check, CheckOp, Scope, new_uuid4
from deskagent.drivers.browser import (
    OperationDefinition,
    ReaderDefinition,
    RequestPolicy,
    SiteProfile,
    TargetDefinition,
)
from deskagent.operator.browser_pair import (
    BrowserPair,
    BrowserPairError,
    BrowserPairLimitError,
    BrowserSearchSpec,
)
from deskagent.safety import StopController, StopReason
from tests.swift_cache import cached_swift_harness, require_swiftc

pytestmark = [pytest.mark.browser, pytest.mark.allow_loopback]

REPO_ROOT = Path(__file__).resolve().parents[2]
_HANDLER = Callable[[str, str, bytes, Mapping[str, str]], tuple[int, dict[str, str], bytes]]


@dataclass(frozen=True)
class _RecordedHit:
    method: str
    path: str
    body: str
    cookie: str
    origin: str


def _html(
    text: str, *, headers: Mapping[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    merged = {"Content-Type": "text/html; charset=utf-8"}
    if headers:
        merged.update(headers)
    return 200, merged, text.encode("utf-8")


def _json_resp(
    payload: Mapping[str, Any], *, status: int = 200
) -> tuple[int, dict[str, str], bytes]:
    return (
        status,
        {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
    )


def _redirect(location: str) -> tuple[int, dict[str, str], bytes]:
    return 302, {"Location": location, "Content-Type": "text/plain"}, b""


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, site: _OrdersTestSite) -> None:
        self.site = site
        super().__init__(("127.0.0.1", 0), _LoopbackHandler)


class _LoopbackHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def _handle(self, method: str) -> None:
        length_raw = self.headers.get("Content-Length", "0") or "0"
        length = int(length_raw) if length_raw.isdigit() else 0
        raw = self.rfile.read(length) if length > 0 else b""
        headers = {k.lower(): v for k, v in self.headers.items()}
        server = cast(_LoopbackServer, self.server)
        status, resp_headers, payload = server.site._dispatch(method, self.path, raw, headers)
        self.send_response(status)
        for key, value in resp_headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        if method != "HEAD" and payload:
            self.wfile.write(payload)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


class _OrdersTestSite:
    """Minimal loopback orders-search fixture with cookie & query recording."""

    def __init__(self, handler: _HANDLER) -> None:
        self._handler = handler
        self._lock = threading.Lock()
        self._hits: list[_RecordedHit] = []
        self._server = _LoopbackServer(self)
        self._thread: threading.Thread | None = None

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{int(self._server.server_address[1])}"

    @property
    def hits(self) -> tuple[_RecordedHit, ...]:
        with self._lock:
            return tuple(self._hits)

    def _dispatch(
        self, method: str, path: str, body: bytes, headers: Mapping[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        with self._lock:
            self._hits.append(
                _RecordedHit(
                    method=method,
                    path=path,
                    body=body.decode("utf-8", "replace"),
                    cookie=headers.get("cookie", ""),
                    origin=headers.get("origin", ""),
                )
            )
        return self._handler(method, path, body, headers)

    def __enter__(self) -> _OrdersTestSite:
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        with contextlib.suppress(Exception):
            self._server.shutdown()
        with contextlib.suppress(Exception):
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _orders_html(
    *,
    title: str = "Orders Search",
    query_label: str = "Search orders",
    button_label: str = "Search",
    layout_tag: str = "div",
    extra_js: str = "",
) -> str:
    return f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>{title}</title></head>
<body>
<{layout_tag} class="search-shell">
  <label for="query">{query_label}</label>
  <input id="query" name="query" type="text" autocomplete="off">
  <button id="search" type="button">{button_label}</button>
</{layout_tag}>
<p id="status" role="status"></p>
<ul id="results" role="list"></ul>
<script>
document.getElementById('search').onclick = async () => {{
  const q = document.getElementById('query').value;
  const res = await fetch('/api/search', {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{query: q, page: 0}}),
  }});
  const data = await res.json();
  const ul = document.getElementById('results');
  ul.replaceChildren();
  for (const row of (data.results || [])) {{
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = row.label + ' (#' + row.id + ')';
    btn.dataset.orderId = String(row.id);
    li.appendChild(btn);
    ul.appendChild(li);
  }}
  document.getElementById('status').textContent = 'Loaded ' + (data.results || []).length + ' rows';
}};
{extra_js}
</script>
</body>
</html>"""


def _scope(origins: Sequence[str], *, account: str = "tenant-test") -> Scope:
    return Scope.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "account": account,
            "roots": [],
            "origins": list(origins),
            "windows": [],
            "policy_rev": 1,
        }
    )


def _search_checks(expected_result_slot: str | None = None) -> tuple[Check, ...]:
    checks = [
        Check(
            reader="orders_search_reader",
            subject="orders:search",
            field="query",
            op=CheckOp.EQ,
            expected_slot="query",
        ),
    ]
    if expected_result_slot is not None:
        checks.append(
            Check(
                reader="orders_search_reader",
                subject="orders:search",
                field="result_id",
                op=CheckOp.EQ,
                expected_slot=expected_result_slot,
            )
        )
    else:
        checks.append(
            Check(
                reader="orders_search_reader",
                subject="orders:search",
                field="result_ids",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        )
    return tuple(checks)


def _custom_orders_profile(*, query_label: str, button_label: str) -> SiteProfile:
    """Orders-compatible site profile with alternate control labels/layout."""
    return SiteProfile(
        id="orders",
        targets=(
            TargetDefinition(
                id="orders_search_query",
                role="textbox",
                name=query_label,
                control_type="input.text",
                actions=("fill", "press"),
                operation="orders.search",
                fill_effect="draft",
                press_effect="read",
                field_kind="search",
                form_submit=True,
                reversible=True,
                result_assertion="status_loaded",
                tags=frozenset({"search", "query", "reversible_draft"}),
            ),
            TargetDefinition(
                id="orders_search_button",
                role="button",
                name=button_label,
                control_type="button",
                actions=("click", "press"),
                operation="orders.search",
                click_effect="read",
                press_effect="read",
                form_submit=True,
                result_assertion="status_loaded",
                tags=frozenset({"search", "read_only"}),
            ),
        ),
        operations={
            "orders.search": OperationDefinition(
                id="orders.search",
                effect="read",
                known_effect=True,
                reversible=False,
                read_only=True,
            ),
        },
        readers={
            "orders_search_reader": ReaderDefinition(
                id="orders_search_reader",
                fields=("query", "result_ids", "result_id"),
                subjects=("orders:search",),
            ),
        },
        request_policy=RequestPolicy(
            allowed_requests={"GET": ("/", "/api/search/status"), "POST": ("/api/search",)},
            blocked_prefixes=("/api/admin",),
        ),
        allow_websockets=False,
    )


def _pids_for_profile(profile_dir: Path) -> list[int]:
    """Return running process PIDs whose command line or env references *profile_dir*."""
    needle = str(profile_dir).encode("utf-8")
    found: list[int] = []
    proc_root = Path("/proc")
    if not proc_root.exists():
        # macOS: -E adds the environment of the user's own processes, also that of ps itself.
        with subprocess.Popen(
            ["ps", "-axwwE", "-o", "pid=,command="], stdout=subprocess.PIPE
        ) as listing:
            output, _ = listing.communicate(timeout=10)
        assert listing.returncode == 0
        for line in output.splitlines():
            if needle in line:
                found.append(int(line.split(None, 1)[0]))
        return [pid for pid in found if pid not in (os.getpid(), listing.pid)]
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        with contextlib.suppress(OSError):
            cmdline = (entry / "cmdline").read_bytes()
            environ = (entry / "environ").read_bytes()
            if needle in cmdline or needle in environ:
                found.append(pid)
    return found


def _make_site(
    *,
    cookie_value: str,
    results_by_query: Mapping[str, list[dict[str, Any]]],
    query_label: str = "Search orders",
    button_label: str = "Search",
    layout_tag: str = "div",
    extra_js: str = "",
    on_search: Callable[[str, str], object] | None = None,
    page_gate: threading.Event | None = None,
    redirect_to: str | None = None,
    return_wrong_query: str | None = None,
    return_wrong_results: list[dict[str, Any]] | None = None,
) -> _OrdersTestSite:
    def handler(
        method: str, path: str, body: bytes, headers: Mapping[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        route = urlsplit(path).path
        if method == "GET" and route == "/":
            if redirect_to is not None:
                return _redirect(redirect_to)
            if page_gate is not None:
                page_gate.wait(timeout=10.0)
            html = _orders_html(
                query_label=query_label,
                button_label=button_label,
                layout_tag=layout_tag,
                extra_js=extra_js,
            )
            return _html(
                html,
                headers={"Set-Cookie": f"sid={cookie_value}; HttpOnly; Path=/"},
            )
        if method == "POST" and route == "/api/search":
            payload = json.loads(body.decode("utf-8"))
            query = str(payload.get("query", ""))
            cookie = headers.get("cookie", "")
            if on_search is not None:
                on_search(query, cookie)
            rows = (
                return_wrong_results
                if return_wrong_results is not None
                else results_by_query.get(query, [])
            )
            response_query = return_wrong_query if return_wrong_query is not None else query
            return _json_resp(
                {
                    "status": "ready",
                    "query": response_query,
                    "results": rows,
                    "revision": 1,
                }
            )
        return 404, {"Content-Type": "text/plain"}, b"not found"

    return _OrdersTestSite(handler)


@pytest.fixture(autouse=True)
def browser_tmp(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Give each test its own TMPDIR; no process or Chromium profile may stay in it."""
    root = Path(tempfile.mkdtemp(prefix="dabp-"))
    monkeypatch.setenv("TMPDIR", str(root))
    try:
        yield root
        deadline = time.monotonic() + 3.0
        while (pids := _pids_for_profile(root)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not pids, "browser or Playwright processes were left running"
        assert not list(root.glob("playwright_chromiumdev_profile-*"))
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.asyncio
async def test_third_worker_is_refused_immediately() -> None:
    # Breaks if MAX_BROWSER_WORKERS cap in BrowserPair.add_worker is removed or queued.
    pair = BrowserPair()
    scope = _scope(["http://127.0.0.1:9999"])
    spec_a = BrowserSearchSpec(
        label="browser-a", scope=scope, query="alpha", checks=_search_checks()
    )
    spec_b = BrowserSearchSpec(
        label="browser-b", scope=scope, query="beta", checks=_search_checks()
    )
    spec_c = BrowserSearchSpec(
        label="browser-c", scope=scope, query="gamma", checks=_search_checks()
    )
    pair.add_worker(spec_a)
    pair.add_worker(spec_b)
    with pytest.raises(BrowserPairLimitError):
        pair.add_worker(spec_c)
    assert set(pair.workers) == {"browser-a", "browser-b"}
    with pytest.raises(BrowserPairLimitError):
        await BrowserPair().run([spec_a, spec_b, spec_c])
    await pair.close()


@pytest.mark.asyncio
async def test_real_overlap_barrier_and_full_isolation() -> None:
    # Breaks if BrowserPair runs workers sequentially (barrier deadlocks/times out)
    # or shares cookies, query slots, profiles, tab ids, proxies, run ids, or receipts.
    barrier = threading.Barrier(2, timeout=8.0)

    def wait_barrier(_query: str, _cookie: str) -> None:
        barrier.wait()

    site_a = _make_site(
        cookie_value="cookie-alpha-secret",
        results_by_query={"alpha": [{"id": 101, "label": "Alpha widget"}]},
        query_label="Find alpha orders",
        button_label="Run alpha",
        layout_tag="section",
        on_search=wait_barrier,
    )
    site_b = _make_site(
        cookie_value="cookie-beta-secret",
        results_by_query={"beta": [{"id": 202, "label": "Beta widget"}]},
        query_label="Find beta orders",
        button_label="Run beta",
        layout_tag="article",
        on_search=wait_barrier,
    )
    with site_a, site_b:
        pair = BrowserPair()
        spec_a = BrowserSearchSpec(
            label="browser-a",
            scope=_scope([site_a.origin], account="tenant-a"),
            query="alpha",
            checks=_search_checks("result_id"),
            extra_slots={"result_id": 101},
            query_label="Find alpha orders",
            search_label="Run alpha",
            site_profile=_custom_orders_profile(
                query_label="Find alpha orders", button_label="Run alpha"
            ),
            deadline_ms=15000,
        )
        spec_b = BrowserSearchSpec(
            label="browser-b",
            scope=_scope([site_b.origin], account="tenant-b"),
            query="beta",
            checks=_search_checks("result_id"),
            extra_slots={"result_id": 202},
            query_label="Find beta orders",
            search_label="Run beta",
            site_profile=_custom_orders_profile(
                query_label="Find beta orders", button_label="Run beta"
            ),
            deadline_ms=15000,
        )
        worker_a = pair.add_worker(spec_a)
        worker_b = pair.add_worker(spec_b)
        assert worker_a.controller is not worker_b.controller
        assert worker_a.authority is not worker_b.authority
        assert worker_a.registry is not worker_b.registry
        assert worker_a.run_id != worker_b.run_id

        started_identities: dict[str, dict[str, Any]] = {}
        orig_close_a = worker_a.driver.close
        orig_close_b = worker_b.driver.close

        async def capture_a() -> None:
            s = worker_a.driver.last_session
            assert s is not None
            started_identities["a"] = {
                "profile": s.profile_dir,
                "proxy_port": s.proxy.port if s.proxy else None,
                "tab_id": s.tab_id,
            }
            await orig_close_a()

        async def capture_b() -> None:
            s = worker_b.driver.last_session
            assert s is not None
            started_identities["b"] = {
                "profile": s.profile_dir,
                "proxy_port": s.proxy.port if s.proxy else None,
                "tab_id": s.tab_id,
            }
            await orig_close_b()

        worker_a.driver.close = capture_a  # type: ignore[method-assign]
        worker_b.driver.close = capture_b  # type: ignore[method-assign]

        results = await pair.run()
        res_a = results["browser-a"]
        res_b = results["browser-b"]
        assert res_a.status == "VERIFIED", res_a
        assert res_b.status == "VERIFIED", res_b
        assert res_a.profile_clean and res_b.profile_clean
        assert res_a.query == "alpha" and res_b.query == "beta"
        assert res_a.tab_id != res_b.tab_id
        assert res_a.run_id != res_b.run_id
        assert set(res_a.receipt_ids).isdisjoint(set(res_b.receipt_ids))

        # Distinct profile dirs, proxy ports, and tab ids; no profile left behind.
        assert started_identities["a"]["profile"] != started_identities["b"]["profile"]
        assert started_identities["a"]["proxy_port"] != started_identities["b"]["proxy_port"]
        assert not started_identities["a"]["profile"].exists()
        assert not started_identities["b"]["profile"].exists()
        assert not _pids_for_profile(started_identities["a"]["profile"])
        assert not _pids_for_profile(started_identities["b"]["profile"])

        # Server-side isolation: no request to A carried B's cookie or query, and vice versa.
        search_hits_a = [h for h in site_a.hits if urlsplit(h.path).path == "/api/search"]
        search_hits_b = [h for h in site_b.hits if urlsplit(h.path).path == "/api/search"]
        assert len(search_hits_a) == 1 and len(search_hits_b) == 1
        assert "cookie-alpha-secret" in search_hits_a[0].cookie
        assert "cookie-beta-secret" not in search_hits_a[0].cookie
        assert "beta" not in search_hits_a[0].body
        assert "cookie-beta-secret" in search_hits_b[0].cookie
        assert "cookie-alpha-secret" not in search_hits_b[0].cookie
        assert "alpha" not in search_hits_b[0].body

        # Result carries no cookies or page text.
        serialized = repr(res_a) + repr(res_b)
        assert "cookie-alpha-secret" not in serialized
        assert "cookie-beta-secret" not in serialized
        assert "Alpha widget" not in serialized
        assert "Beta widget" not in serialized


@pytest.mark.asyncio
async def test_same_origin_still_gets_distinct_profiles_proxies_tabs_and_receipts() -> None:
    # Breaks if same-origin workers reuse profile_dir, proxy, tab_id, run_id, or receipts.
    site = _make_site(
        cookie_value="shared-origin-cookie",
        results_by_query={
            "alpha": [{"id": 11, "label": "Alpha item"}],
            "beta": [{"id": 22, "label": "Beta item"}],
        },
    )
    with site:
        pair = BrowserPair()
        spec_a = BrowserSearchSpec(
            label="browser-a",
            scope=_scope([site.origin]),
            query="alpha",
            checks=_search_checks("result_id"),
            extra_slots={"result_id": 11},
        )
        spec_b = BrowserSearchSpec(
            label="browser-b",
            scope=_scope([site.origin]),
            query="beta",
            checks=_search_checks("result_id"),
            extra_slots={"result_id": 22},
        )
        worker_a = pair.add_worker(spec_a)
        worker_b = pair.add_worker(spec_b)
        captured: dict[str, tuple[Path | None, int | None]] = {}
        orig_a, orig_b = worker_a.driver.close, worker_b.driver.close

        async def cap_a() -> None:
            s = worker_a.driver.last_session
            captured["a"] = (s.profile_dir if s else None, s.proxy.port if s and s.proxy else None)
            await orig_a()

        async def cap_b() -> None:
            s = worker_b.driver.last_session
            captured["b"] = (s.profile_dir if s else None, s.proxy.port if s and s.proxy else None)
            await orig_b()

        worker_a.driver.close = cap_a  # type: ignore[method-assign]
        worker_b.driver.close = cap_b  # type: ignore[method-assign]
        results = await pair.run()
        assert results["browser-a"].status == "VERIFIED"
        assert results["browser-b"].status == "VERIFIED"
        assert results["browser-a"].tab_id != results["browser-b"].tab_id
        assert results["browser-a"].run_id != results["browser-b"].run_id
        assert captured["a"][0] != captured["b"][0]
        assert captured["a"][1] != captured["b"][1]
        assert set(results["browser-a"].receipt_ids).isdisjoint(
            set(results["browser-b"].receipt_ids)
        )


@pytest.mark.asyncio
async def test_close_stop_fail_and_crash_of_a_preserve_b() -> None:
    # Breaks if stopping/closing/failing/crashing worker A trips parent or worker B.
    b_started = threading.Event()
    b_release = threading.Event()

    def mark_b(_q: str, _c: str) -> None:
        b_started.set()
        b_release.wait(timeout=8.0)

    site_a = _make_site(
        cookie_value="ca",
        results_by_query={"alpha": [{"id": 1, "label": "A"}]},
        on_search=lambda _q, _c: threading.Event().wait(timeout=8.0),
    )
    site_b = _make_site(
        cookie_value="cb",
        results_by_query={"beta": [{"id": 2, "label": "B"}]},
        on_search=mark_b,
    )
    with site_a, site_b:
        # Case 1: close A while B waits.
        pair = BrowserPair()
        pair.add_worker(
            BrowserSearchSpec(
                label="browser-a",
                scope=_scope([site_a.origin]),
                query="alpha",
                checks=_search_checks(),
            )
        )
        pair.add_worker(
            BrowserSearchSpec(
                label="browser-b",
                scope=_scope([site_b.origin]),
                query="beta",
                checks=_search_checks(),
            )
        )
        run_task = asyncio.create_task(pair.run())
        assert await asyncio.to_thread(b_started.wait, 10.0)
        await pair.close_worker("browser-a")
        assert not pair.controller.stopped
        assert not pair.workers["browser-b"].controller.stopped
        b_release.set()
        results = await asyncio.wait_for(run_task, timeout=15.0)
        assert results["browser-a"].status == "CANCELLED"
        assert results["browser-b"].status == "VERIFIED"
        assert results["browser-a"].profile_clean and results["browser-b"].profile_clean

        # Case 2: stop A while B waits.
        b_started.clear()
        b_release.clear()
        pair2 = BrowserPair()
        pair2.add_worker(
            BrowserSearchSpec(
                label="browser-a",
                scope=_scope([site_a.origin]),
                query="alpha",
                checks=_search_checks(),
            )
        )
        pair2.add_worker(
            BrowserSearchSpec(
                label="browser-b",
                scope=_scope([site_b.origin]),
                query="beta",
                checks=_search_checks(),
            )
        )
        run_task2 = asyncio.create_task(pair2.run())
        assert await asyncio.to_thread(b_started.wait, 10.0)
        pair2.stop_worker("browser-a", StopReason.OPERATOR)
        assert not pair2.controller.stopped
        assert not pair2.workers["browser-b"].controller.stopped
        b_release.set()
        results2 = await asyncio.wait_for(run_task2, timeout=15.0)
        assert results2["browser-a"].status == "CANCELLED"
        assert results2["browser-b"].status == "VERIFIED"
        assert results2["browser-a"].profile_clean and results2["browser-b"].profile_clean

    # Case 3: A fails to find selector, B finishes.
    b_started.clear()
    b_release.clear()
    bad_a = _make_site(
        cookie_value="ca",
        results_by_query={"alpha": [{"id": 1, "label": "A"}]},
        query_label="Wrong field",
    )
    good_b = _make_site(
        cookie_value="cb",
        results_by_query={"beta": [{"id": 2, "label": "B"}]},
        on_search=mark_b,
    )
    with bad_a, good_b:
        pair3 = BrowserPair()
        pair3.add_worker(
            BrowserSearchSpec(
                label="browser-a",
                scope=_scope([bad_a.origin]),
                query="alpha",
                checks=_search_checks(),
            )
        )
        pair3.add_worker(
            BrowserSearchSpec(
                label="browser-b",
                scope=_scope([good_b.origin]),
                query="beta",
                checks=_search_checks(),
            )
        )
        t3 = asyncio.create_task(pair3.run())
        assert await asyncio.to_thread(b_started.wait, 10.0)
        b_release.set()
        res3 = await asyncio.wait_for(t3, timeout=15.0)
        assert res3["browser-a"].status == "FAILED"
        assert res3["browser-a"].error_code == "target_not_found"
        assert res3["browser-b"].status == "VERIFIED"
        assert res3["browser-a"].profile_clean and res3["browser-b"].profile_clean

    # Case 4: A's browser process is killed (SIGKILL) while B waits; B finishes.
    a_started = threading.Event()
    b_started.clear()
    b_release.clear()

    def mark_a(_q: str, _c: str) -> None:
        a_started.set()
        threading.Event().wait(timeout=8.0)

    crash_a = _make_site(
        cookie_value="ca",
        results_by_query={"alpha": [{"id": 1, "label": "A"}]},
        on_search=mark_a,
    )
    survive_b = _make_site(
        cookie_value="cb",
        results_by_query={"beta": [{"id": 2, "label": "B"}]},
        on_search=mark_b,
    )
    with crash_a, survive_b:
        pair4 = BrowserPair()
        wa = pair4.add_worker(
            BrowserSearchSpec(
                label="browser-a",
                scope=_scope([crash_a.origin]),
                query="alpha",
                checks=_search_checks(),
            )
        )
        pair4.add_worker(
            BrowserSearchSpec(
                label="browser-b",
                scope=_scope([survive_b.origin]),
                query="beta",
                checks=_search_checks(),
            )
        )
        t4 = asyncio.create_task(pair4.run())
        assert await asyncio.to_thread(a_started.wait, 10.0)
        assert await asyncio.to_thread(b_started.wait, 10.0)
        assert wa.profile_dir is not None
        pids = _pids_for_profile(wa.profile_dir)
        assert pids, "expected Chromium PIDs belonging to worker A"
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        b_release.set()
        res4 = await asyncio.wait_for(t4, timeout=15.0)
        assert res4["browser-a"].status in ("FAILED", "CANCELLED")
        assert res4["browser-b"].status == "VERIFIED"
        assert res4["browser-a"].profile_clean and res4["browser-b"].profile_clean


@pytest.mark.asyncio
async def test_parent_stop_cancels_delayed_responses_and_cleans_both_profiles() -> None:
    # Breaks if parent StopController does not cascade to cancel in-flight waits
    # inside delayed responses and remove both profiles quickly.
    arrived = threading.Barrier(2, timeout=8.0)
    never = threading.Event()

    def block(_q: str, _c: str) -> None:
        arrived.wait()
        never.wait(timeout=15.0)

    site_a = _make_site(cookie_value="ca", results_by_query={}, on_search=block)
    site_b = _make_site(cookie_value="cb", results_by_query={}, on_search=block)
    with site_a, site_b:
        pair = BrowserPair()
        wa = pair.add_worker(
            BrowserSearchSpec(
                label="browser-a",
                scope=_scope([site_a.origin]),
                query="alpha",
                checks=_search_checks(),
                deadline_ms=20000,
            )
        )
        wb = pair.add_worker(
            BrowserSearchSpec(
                label="browser-b",
                scope=_scope([site_b.origin]),
                query="beta",
                checks=_search_checks(),
                deadline_ms=20000,
            )
        )
        task = asyncio.create_task(pair.run())
        await asyncio.to_thread(arrived.wait)
        prof_a, prof_b = wa.profile_dir, wb.profile_dir
        assert prof_a is not None and prof_b is not None
        t0 = time.monotonic()
        pair.stop(StopReason.USER_ESCAPE)
        results = await asyncio.wait_for(task, timeout=6.0)
        elapsed = time.monotonic() - t0
        never.set()
        assert elapsed < 5.0
        assert results["browser-a"].status == "CANCELLED"
        assert results["browser-b"].status == "CANCELLED"
        assert results["browser-a"].profile_clean and results["browser-b"].profile_clean
        assert not prof_a.exists() and not prof_b.exists()
        assert not _pids_for_profile(prof_a) and not _pids_for_profile(prof_b)


@pytest.mark.asyncio
async def test_outside_cancel_during_start_cleans_profiles() -> None:
    # Breaks if BrowserSession.start() swallows/skips teardown on asyncio.CancelledError.
    page_gate = threading.Event()
    site_a = _make_site(cookie_value="ca", results_by_query={}, page_gate=page_gate)
    site_b = _make_site(cookie_value="cb", results_by_query={}, page_gate=page_gate)
    with site_a, site_b:
        pair = BrowserPair()
        wa = pair.add_worker(
            BrowserSearchSpec(
                label="browser-a",
                scope=_scope([site_a.origin]),
                query="alpha",
                checks=_search_checks(),
                deadline_ms=20000,
            )
        )
        wb = pair.add_worker(
            BrowserSearchSpec(
                label="browser-b",
                scope=_scope([site_b.origin]),
                query="beta",
                checks=_search_checks(),
                deadline_ms=20000,
            )
        )
        task = asyncio.create_task(pair.run())
        # Wait until at least one server hit arrived (both browsers started & loading page).
        deadline = time.monotonic() + 10.0
        while (not site_a.hits or not site_b.hits) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert site_a.hits and site_b.hits
        prof_a, prof_b = wa.profile_dir, wb.profile_dir
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=8.0)
        page_gate.set()
        if prof_a is not None:
            assert not prof_a.exists()
            assert not _pids_for_profile(prof_a)
        if prof_b is not None:
            assert not prof_b.exists()
            assert not _pids_for_profile(prof_b)


def _one_spec(site: _OrdersTestSite) -> BrowserSearchSpec:
    return BrowserSearchSpec(
        label="browser-a",
        scope=_scope([site.origin]),
        query="alpha",
        checks=_search_checks(),
        deadline_ms=20000,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("delay_s", [0.0, 0.1, 0.3, 0.5, 0.8])
async def test_cancel_while_browser_starts_leaves_nothing(delay_s: float) -> None:
    # Breaks if a cancellation during Playwright or Chromium startup loses the process
    # handle; the browser_tmp fixture checks for processes and profiles.
    page_gate = threading.Event()  # a fast machine must not finish the search first
    with _make_site(cookie_value="ca", results_by_query={}, page_gate=page_gate) as site:
        pair = BrowserPair()
        worker = pair.add_worker(_one_spec(site))
        task = asyncio.create_task(pair.run())
        await asyncio.sleep(delay_s)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=12.0)
        page_gate.set()
        assert worker.closed and worker.profile_clean and worker.cleanup_error is None


@pytest.mark.asyncio
async def test_repeated_cancel_and_late_stop_do_not_cut_cleanup_short() -> None:
    # Breaks if cleanup runs in the cancelled task: later cancels would skip closing.
    arrived, never = threading.Event(), threading.Event()

    def block(_q: str, _c: str) -> None:
        arrived.set()
        never.wait(timeout=10.0)

    with _make_site(cookie_value="ca", results_by_query={}, on_search=block) as site:
        pair = BrowserPair()
        worker = pair.add_worker(_one_spec(site))
        task = asyncio.create_task(pair.run())
        assert await asyncio.to_thread(arrived.wait, 10.0)
        task.cancel()
        for _ in range(20):
            await asyncio.sleep(0.005)
            task.cancel()
        await asyncio.to_thread(pair.stop, StopReason.USER_ESCAPE)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=12.0)
        never.set()
        assert worker.closed and worker.profile_clean and worker.cleanup_error is None
        assert worker.profile_dir is not None and not worker.profile_dir.exists()


@pytest.mark.asyncio
async def test_stop_from_another_thread_ends_search_and_pair_runs_once() -> None:
    # Breaks if the stop hook cancels from the wrong thread, or hooks stay registered.
    arrived, never = threading.Event(), threading.Event()

    def block(_q: str, _c: str) -> None:
        arrived.set()
        never.wait(timeout=10.0)

    with _make_site(cookie_value="ca", results_by_query={}, on_search=block) as site:
        parent = StopController()
        pair = BrowserPair(controller=parent)
        pair.add_worker(_one_spec(site))
        assert parent._hooks
        task = asyncio.create_task(pair.run())
        assert await asyncio.to_thread(arrived.wait, 10.0)
        await asyncio.to_thread(parent.trip, StopReason.USER_ESCAPE)
        results = await asyncio.wait_for(task, timeout=6.0)
        never.set()
        assert results["browser-a"].status == "CANCELLED"
        assert not parent._hooks
        with pytest.raises(BrowserPairError):
            await pair.run()


@pytest.mark.asyncio
async def test_forbidden_navigation_during_result_read_is_blocked() -> None:
    # Breaks if only the time before the reads is checked for blocked navigations.
    other = _make_site(cookie_value="other", results_by_query={})
    site = _make_site(cookie_value="ca", results_by_query={"alpha": [{"id": 1, "label": "Alpha"}]})
    with other, site:
        pair = BrowserPair()
        worker = pair.add_worker(_one_spec(site))
        real_read = worker.driver.read

        async def read_then_leave(check: Check, deadline_ns: int) -> Any:
            verdict = await real_read(check, deadline_ns)
            with contextlib.suppress(Exception):
                await worker.driver.session.page.goto(other.origin + "/", timeout=2000)
            return verdict

        worker.driver.read = read_then_leave  # type: ignore[method-assign, assignment]
        results = await pair.run()
        assert results["browser-a"].status == "BLOCKED"
        assert not other.hits


@pytest.mark.asyncio
async def test_allowlist_redirect_and_cross_worker_origin_refused() -> None:
    # Breaks if allowlist/proxy fails to block redirects or cross-worker requests.
    sentinel_site = _make_site(cookie_value="sentinel", results_by_query={})
    site_b = _make_site(
        cookie_value="cb",
        results_by_query={"beta": [{"id": 202, "label": "Beta"}]},
    )
    with sentinel_site, site_b:
        redirect_site = _make_site(
            cookie_value="cr",
            results_by_query={},
            redirect_to=sentinel_site.origin + "/",
        )
        with redirect_site:
            pair = BrowserPair()
            results = await pair.run(
                [
                    BrowserSearchSpec(
                        label="browser-a",
                        scope=_scope([redirect_site.origin]),
                        query="alpha",
                        checks=_search_checks(),
                    ),
                    BrowserSearchSpec(
                        label="browser-b",
                        scope=_scope([site_b.origin]),
                        query="beta",
                        checks=_search_checks(),
                    ),
                ]
            )
            assert results["browser-a"].status == "BLOCKED"
            assert results["browser-a"].error_code == "blocked"
            assert results["browser-b"].status == "VERIFIED"
            assert not sentinel_site.hits

        # Worker A tries to fetch worker B's origin directly on search click.
        cross_site_a = _make_site(
            cookie_value="ca",
            results_by_query={"alpha": [{"id": 101, "label": "Alpha"}]},
            extra_js=f"window.addEventListener('load', () => {{ fetch('{site_b.origin}/api/search', {{method:'POST', body:'{{\"query\":\"steal\"}}'}}).catch(()=>{{}}); }});",
        )
        hits_before = len(site_b.hits)
        with cross_site_a:
            pair2 = BrowserPair()
            results2 = await pair2.run(
                [
                    BrowserSearchSpec(
                        label="browser-a",
                        scope=_scope([cross_site_a.origin]),
                        query="alpha",
                        checks=_search_checks(),
                    ),
                    BrowserSearchSpec(
                        label="browser-b",
                        scope=_scope([site_b.origin]),
                        query="beta",
                        checks=_search_checks(),
                    ),
                ]
            )
            assert results2["browser-b"].status == "VERIFIED"
            cross_hits = [
                h for h in site_b.hits[hits_before:] if "steal" in h.body or "ca" in h.cookie
            ]
            assert not cross_hits, f"cross-worker origin was reached: {cross_hits}"

        # Direct start_url outside allowlist is refused.
        pair3 = BrowserPair()
        results3 = await pair3.run(
            [
                BrowserSearchSpec(
                    label="browser-a",
                    scope=_scope([site_b.origin]),
                    start_url=sentinel_site.origin + "/",
                    query="alpha",
                    checks=_search_checks(),
                ),
                BrowserSearchSpec(
                    label="browser-b",
                    scope=_scope([site_b.origin]),
                    query="beta",
                    checks=_search_checks(),
                ),
            ]
        )
        assert results3["browser-a"].status == "FAILED"
        assert results3["browser-b"].status == "VERIFIED"
        assert not sentinel_site.hits


@pytest.mark.asyncio
async def test_wrong_result_from_b_not_verified_by_a_reader() -> None:
    # Breaks if A's reader trusts page DOM or accepts B's result/query instead of A's own check.
    site_a = _make_site(
        cookie_value="ca",
        results_by_query={},
        return_wrong_query="beta",
        return_wrong_results=[{"id": 202, "label": "Beta order"}],
    )
    with site_a:
        pair = BrowserPair()
        results = await pair.run(
            [
                BrowserSearchSpec(
                    label="browser-a",
                    scope=_scope([site_a.origin]),
                    query="alpha",
                    checks=_search_checks("result_id"),
                    extra_slots={"result_id": 101},
                )
            ]
        )
        assert results["browser-a"].status == "FAILED"
        assert results["browser-a"].error_code == "verification_failed"
        assert results["browser-a"].profile_clean


@pytest.mark.asyncio
async def test_cleanup_error_on_a_does_not_skip_b_and_reports_profile_clean() -> None:
    # Breaks if worker A's cleanup raising skips worker B's cleanup or hides profile_clean=False.
    site_a = _make_site(
        cookie_value="ca", results_by_query={"alpha": [{"id": 1, "label": "Alpha"}]}
    )
    site_b = _make_site(cookie_value="cb", results_by_query={"beta": [{"id": 2, "label": "Beta"}]})
    with site_a, site_b:
        pair = BrowserPair()
        wa = pair.add_worker(
            BrowserSearchSpec(
                label="browser-a",
                scope=_scope([site_a.origin]),
                query="alpha",
                checks=_search_checks(),
            )
        )
        wb = pair.add_worker(
            BrowserSearchSpec(
                label="browser-b",
                scope=_scope([site_b.origin]),
                query="beta",
                checks=_search_checks(),
            )
        )
        real_close_a = wa.driver.close

        async def broken_close() -> None:
            raise RuntimeError("boom during cleanup")

        wa.driver.close = broken_close  # type: ignore[method-assign]
        try:
            results = await pair.run()
            assert results["browser-a"].cleanup_error == "cleanup_failed:RuntimeError"
            assert results["browser-a"].profile_clean is False
            assert results["browser-b"].cleanup_error is None
            assert results["browser-b"].profile_clean is True
            assert wb.profile_dir is None or not wb.profile_dir.exists()
        finally:
            await real_close_a()
        if wa.profile_dir is not None:
            assert not wa.profile_dir.exists()


@pytest.mark.asyncio
async def test_bounds_events_are_strict_private_free_and_errors_do_not_disturb_search() -> None:
    # Breaks if bounds event leaks text/URL/query, guesses window_rect in headless mode,
    # emits non-increasing seq, or fails the search when notify_host raises.
    events: list[tuple[str, dict[str, Any]]] = []
    lock = threading.Lock()

    def record_event(kind: str, body: Mapping[str, Any]) -> None:
        with lock:
            events.append((kind, dict(body)))
        if body.get("type") == "browser_target_bounds":
            raise RuntimeError("host callback failure")

    site_a = _make_site(
        cookie_value="super-secret-cookie",
        results_by_query={"alpha-query-token": [{"id": 101, "label": "Private order label"}]},
    )
    with site_a:
        pair = BrowserPair(notify_host=record_event)
        wa = pair.add_worker(
            BrowserSearchSpec(
                label="browser-a",
                scope=_scope([site_a.origin]),
                query="alpha-query-token",
                checks=_search_checks(),
            )
        )
        results = await pair.run()
        assert results["browser-a"].status == "VERIFIED"
        assert wa.notify_errors >= 2

        bounds_events = [
            body
            for kind, body in events
            if kind == "event" and body.get("type") == "browser_target_bounds"
        ]
        assert len(bounds_events) == 2  # fill + click
        seqs = [item["seq"] for item in bounds_events]
        assert seqs == [1, 2]
        for item in bounds_events:
            assert set(item.keys()) == {"type", "worker", "tab_id", "seq", "viewport_rect"}
            assert "window_rect" not in item  # headless never guesses screen position
            assert item["worker"] == "browser-a"
            assert item["tab_id"] == results["browser-a"].tab_id
            rect = item["viewport_rect"]
            assert set(rect.keys()) == {"x", "y", "width", "height"}
            assert rect["width"] > 0 and rect["height"] > 0
            text = json.dumps(item)
            assert "alpha-query-token" not in text
            assert "Search orders" not in text
            assert "super-secret-cookie" not in text
            assert "127.0.0.1" not in text

        # The host learns first that the worker is active and last that it ended.
        assert events[0] == ("event", {"type": "browser_worker_started", "worker": "browser-a"})
        assert events[-1] == ("event", {"type": "browser_worker_ended", "worker": "browser-a"})
        assert len(events) == 4


@pytest.mark.asyncio
async def test_headed_bounds_emit_all_three_keys_and_cache_browser_pid() -> None:
    # Breaks if headed reports omit browser_pid/viewport_size or re-read browser_pid every event.
    from deskagent.contracts.types import Scope
    from deskagent.drivers.browser.act import BrowserDriver
    from deskagent.drivers.browser.session import BrowserSession, BrowserSessionConfig

    fake_pid = os.getpid() + 10_000
    calls: dict[str, int] = {"process_info": 0, "layout_metrics": 0, "window_bounds": 0}

    class FakeBrowserCDP:
        async def send(self, method: str, params: Any = None) -> dict[str, Any]:
            del params
            assert method == "SystemInfo.getProcessInfo"
            calls["process_info"] += 1
            return {
                "processInfo": [
                    {"type": "renderer", "id": fake_pid + 1},
                    {"type": "browser", "id": fake_pid},
                ]
            }

        async def detach(self) -> None:
            return None

    class FakeBrowser:
        async def new_browser_cdp_session(self) -> FakeBrowserCDP:
            return FakeBrowserCDP()

    class FakePageCDP:
        async def send(self, method: str, params: Any = None) -> dict[str, Any]:
            del params
            if method == "Browser.getWindowForTarget":
                calls["window_bounds"] += 1
                return {"bounds": {"left": 100, "top": 200, "width": 1280, "height": 900}}
            if method == "Page.getLayoutMetrics":
                calls["layout_metrics"] += 1
                return {"cssVisualViewport": {"clientWidth": 1280, "clientHeight": 820}}
            raise AssertionError(f"unexpected CDP method: {method}")

    class FakeContext:
        async def new_cdp_session(self, page: Any) -> FakePageCDP:
            del page
            return FakePageCDP()

    class FakePage:
        def is_closed(self) -> bool:
            return False

    class FakeLocator:
        async def bounding_box(self, timeout: int = 150) -> dict[str, float]:
            del timeout
            return {"x": 20.0, "y": 40.0, "width": 120.0, "height": 32.0}

    class FakeTarget:
        locator = FakeLocator()

    session = BrowserSession(
        BrowserSessionConfig(origins=("http://127.0.0.1:9999",), headless=False)
    )
    session._browser = FakeBrowser()  # type: ignore[assignment]
    session._context = FakeContext()  # type: ignore[assignment]
    session._page = FakePage()  # type: ignore[assignment]
    session._tab_id = "tab-headed-1"
    session._started = True

    emitted: list[dict[str, Any]] = []
    driver = BrowserDriver(
        headless=False,
        worker_label="browser-a",
        on_target_bounds=emitted.append,
    )
    driver._session = session
    driver._scope = Scope.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "account": "tenant-test",
            "roots": [],
            "origins": ["http://127.0.0.1:9999"],
            "windows": [],
            "policy_rev": 1,
        }
    )

    await driver._emit_target_bounds(FakeTarget(), remaining_ms=5000)
    await driver._emit_target_bounds(FakeTarget(), remaining_ms=5000)
    assert len(emitted) == 2
    assert calls["process_info"] == 1  # cached once per session
    assert calls["window_bounds"] == 2
    assert calls["layout_metrics"] == 2
    for idx, item in enumerate(emitted, start=1):
        assert set(item.keys()) == {
            "type",
            "worker",
            "tab_id",
            "seq",
            "viewport_rect",
            "window_rect",
            "browser_pid",
            "viewport_size",
        }
        assert item["seq"] == idx
        assert item["window_rect"] == {"x": 100.0, "y": 200.0, "width": 1280.0, "height": 900.0}
        assert item["browser_pid"] == fake_pid
        assert item["viewport_size"] == {"width": 1280.0, "height": 820.0}

    # Playwright's guess for the toolbar is some points off: a measured page top wins.
    session._page_top = 87.0
    await driver._emit_target_bounds(FakeTarget(), remaining_ms=5000)
    assert emitted[-1]["viewport_size"] == {"width": 1280.0, "height": 813.0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_mode",
    [
        "own_pid",
        "bool_pid",
        "duplicate_browser",
        "missing_css_visual",
        "window_rect_none",
        "pid_raises",
    ],
)
async def test_headed_bounds_partial_or_failing_cdp_omits_all_three_keys(
    failure_mode: str,
) -> None:
    # Breaks if any partial subset of headed keys leaks when one CDP call fails or returns invalid data.
    from deskagent.drivers.browser.act import BrowserDriver
    from deskagent.drivers.browser.session import BrowserSession, BrowserSessionConfig

    fake_pid = os.getpid() + 10_000

    class FakeBrowserCDP:
        async def send(self, method: str, params: Any = None) -> dict[str, Any]:
            del method, params
            if failure_mode == "own_pid":
                return {"processInfo": [{"type": "browser", "id": os.getpid()}]}
            if failure_mode == "bool_pid":
                return {"processInfo": [{"type": "browser", "id": True}]}
            if failure_mode == "duplicate_browser":
                return {
                    "processInfo": [
                        {"type": "browser", "id": fake_pid},
                        {"type": "browser", "id": fake_pid + 1},
                    ]
                }
            if failure_mode == "pid_raises":
                raise RuntimeError("cdp failure")
            return {"processInfo": [{"type": "browser", "id": fake_pid}]}

        async def detach(self) -> None:
            return None

    class FakeBrowser:
        async def new_browser_cdp_session(self) -> FakeBrowserCDP:
            return FakeBrowserCDP()

    class FakePageCDP:
        async def send(self, method: str, params: Any = None) -> dict[str, Any]:
            del params
            if method == "Browser.getWindowForTarget":
                if failure_mode == "window_rect_none":
                    return {}
                return {"bounds": {"left": 100, "top": 200, "width": 1280, "height": 900}}
            if failure_mode == "missing_css_visual":
                return {"layoutViewport": {"clientWidth": 1280, "clientHeight": 820}}
            return {"cssVisualViewport": {"clientWidth": 1280, "clientHeight": 820}}

    class FakeContext:
        async def new_cdp_session(self, page: Any) -> FakePageCDP:
            del page
            return FakePageCDP()

    class FakePage:
        def is_closed(self) -> bool:
            return False

    class FakeLocator:
        async def bounding_box(self, timeout: int = 150) -> dict[str, float]:
            del timeout
            return {"x": 20.0, "y": 40.0, "width": 120.0, "height": 32.0}

    class FakeTarget:
        locator = FakeLocator()

    session = BrowserSession(
        BrowserSessionConfig(origins=("http://127.0.0.1:9999",), headless=False)
    )
    session._browser = FakeBrowser()  # type: ignore[assignment]
    session._context = FakeContext()  # type: ignore[assignment]
    session._page = FakePage()  # type: ignore[assignment]
    session._tab_id = "tab-headed-fail"
    session._started = True

    emitted: list[dict[str, Any]] = []
    driver = BrowserDriver(
        headless=False,
        worker_label="browser-a",
        on_target_bounds=emitted.append,
    )
    driver._session = session
    await driver._emit_target_bounds(FakeTarget(), remaining_ms=5000)
    assert len(emitted) == 1
    assert set(emitted[0].keys()) == {"type", "worker", "tab_id", "seq", "viewport_rect"}
    assert "window_rect" not in emitted[0]
    assert "browser_pid" not in emitted[0]
    assert "viewport_size" not in emitted[0]


@pytest.mark.asyncio
async def test_headed_bounds_slow_cdp_stays_within_time_limit() -> None:
    # Breaks if window_rect, browser_pid and viewport_size each get a separate full timeout.
    from deskagent.drivers.browser.act import BrowserDriver
    from deskagent.drivers.browser.session import BrowserSession, BrowserSessionConfig

    class SlowSession(BrowserSession):
        async def browser_window_rect(self, *, timeout_ms: int = 150) -> dict[str, float] | None:
            del timeout_ms
            await asyncio.sleep(0.15)
            return {"x": 0.0, "y": 0.0, "width": 800.0, "height": 600.0}

        async def browser_pid(self, *, timeout_ms: int = 150) -> int | None:
            del timeout_ms
            await asyncio.sleep(0.15)
            return os.getpid() + 10_000

        async def browser_viewport_size(self, *, timeout_ms: int = 150) -> dict[str, float] | None:
            del timeout_ms
            await asyncio.sleep(0.15)
            return {"width": 800.0, "height": 520.0}

    class FakeLocator:
        async def bounding_box(self, timeout: int = 150) -> dict[str, float]:
            del timeout
            return {"x": 10.0, "y": 20.0, "width": 50.0, "height": 20.0}

    class FakeTarget:
        locator = FakeLocator()

    session = SlowSession(BrowserSessionConfig(origins=("http://127.0.0.1:9999",), headless=False))
    session._tab_id = "tab-slow"
    session._started = True

    emitted: list[dict[str, Any]] = []
    driver = BrowserDriver(
        headless=False,
        worker_label="browser-a",
        on_target_bounds=emitted.append,
    )
    driver._session = session
    t0 = time.monotonic()
    await driver._emit_target_bounds(FakeTarget(), remaining_ms=5000)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.35, f"slow CDP exceeded shared report budget: {elapsed:.3f}s"
    assert len(emitted) == 1
    assert set(emitted[0].keys()) == {"type", "worker", "tab_id", "seq", "viewport_rect"}


@pytest.mark.asyncio
async def test_browser_session_headless_never_reads_pid_or_viewport_size() -> None:
    # Breaks if headless mode invokes CDP for browser_pid or browser_viewport_size.
    from deskagent.drivers.browser.session import BrowserSession, BrowserSessionConfig

    class ExplodingBrowser:
        async def new_browser_cdp_session(self) -> Any:
            raise AssertionError("headless mode must not open browser CDP session")

    class ExplodingContext:
        async def new_cdp_session(self, page: Any) -> Any:
            del page
            raise AssertionError("headless mode must not open page CDP session")

    session = BrowserSession(
        BrowserSessionConfig(origins=("http://127.0.0.1:9999",), headless=True)
    )
    session._browser = ExplodingBrowser()  # type: ignore[assignment]
    session._context = ExplodingContext()  # type: ignore[assignment]
    session._started = True
    assert await session.browser_pid() is None
    assert await session.browser_viewport_size() is None
    assert await session.browser_window_rect() is None


@pytest.mark.macos
def test_swift_browser_target_bounds_store() -> None:
    # Breaks if Swift validation accepts invalid/stale/unknown/ended/partial bounds events.
    swiftc = require_swiftc()
    binary = cached_swift_harness(
        swiftc,
        [
            str(REPO_ROOT / "mac/DeskAgent/Bridge.swift"),
            str(REPO_ROOT / "tests/fixtures/browser_target_bounds_harness.swift"),
        ],
    )
    proc = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "OK"


@pytest.mark.macos
def test_swift_worker_cursors_geometry() -> None:
    # Breaks if pure cursor geometry miscomputes display moves, offsets, occlusion, resize or expiry.
    swiftc = require_swiftc()
    binary = cached_swift_harness(
        swiftc,
        [
            str(REPO_ROOT / "mac/DeskAgent/Bridge.swift"),
            str(REPO_ROOT / "mac/DeskAgent/PanelPlacement.swift"),
            str(REPO_ROOT / "mac/DeskAgent/WorkerCursors.swift"),
            str(REPO_ROOT / "tests/fixtures/worker_cursors_harness.swift"),
        ],
    )
    proc = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "OK"


@pytest.mark.macos
def test_swift_worker_cursor_panels() -> None:
    # Breaks if cursor panels intercept clicks, take focus, leak timers, or stay visible after end/stop/reset/expiry.
    swiftc = require_swiftc()
    binary = cached_swift_harness(
        swiftc,
        [
            str(REPO_ROOT / "mac/DeskAgent/Bridge.swift"),
            str(REPO_ROOT / "mac/DeskAgent/PanelPlacement.swift"),
            str(REPO_ROOT / "mac/DeskAgent/WorkerCursors.swift"),
            str(REPO_ROOT / "mac/DeskAgent/WorkerCursorController.swift"),
            str(REPO_ROOT / "tests/fixtures/worker_cursor_panels_harness.swift"),
        ],
    )
    proc = subprocess.run([str(binary)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert proc.stdout.strip() == "OK"
