"""CU-26 tests for BrowserSearchWorker.pause() and resume().

Uses loopback-only fixture servers and real sandboxed Chromium instances
(matching ``test_browser_pair.py``). Marked ``browser`` and ``allow_loopback``.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast

import pytest

from deskagent.contracts.actions import ResultEffect, ResultStatus
from deskagent.contracts.errors import ErrorCode
from deskagent.contracts.types import Check, CheckOp, Scope, new_uuid4
from deskagent.operator.browser_pair import (
    BrowserPair,
    BrowserSearchSpec,
)
from deskagent.safety import StopController, StopReason

pytestmark = [pytest.mark.browser, pytest.mark.allow_loopback]

_HANDLER = Callable[[str, str, bytes, Mapping[str, str]], tuple[int, dict[str, str], bytes]]


@dataclass(frozen=True)
class _Hit:
    method: str
    path: str
    body: str


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, site: _Site) -> None:
        self.site = site
        super().__init__(("127.0.0.1", 0), _HandlerCls)


class _HandlerCls(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def _handle(self, method: str) -> None:
        length_raw = self.headers.get("Content-Length", "0") or "0"
        length = int(length_raw) if length_raw.isdigit() else 0
        raw = self.rfile.read(length) if length > 0 else b""
        headers = {k.lower(): v for k, v in self.headers.items()}
        server = cast(_Server, self.server)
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


class _Site:
    def __init__(self, handler: _HANDLER) -> None:
        self._handler = handler
        self._lock = threading.Lock()
        self._hits: list[_Hit] = []
        self._server = _Server(self)
        self._thread: threading.Thread | None = None

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{int(self._server.server_address[1])}"

    @property
    def hits(self) -> tuple[_Hit, ...]:
        with self._lock:
            return tuple(self._hits)

    def _dispatch(
        self, method: str, path: str, body: bytes, headers: Mapping[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        with self._lock:
            self._hits.append(_Hit(method=method, path=path, body=body.decode("utf-8", "replace")))
        return self._handler(method, path, body, headers)

    def __enter__(self) -> _Site:
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3.0)


def _html(text: str) -> tuple[int, dict[str, str], bytes]:
    return 200, {"Content-Type": "text/html; charset=utf-8"}, text.encode("utf-8")


def _json(payload: Mapping[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return (
        200,
        {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"},
        json.dumps(payload, separators=(",", ":")).encode("utf-8"),
    )


def _orders_page() -> str:
    return """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Orders Search</title></head>
<body>
<div class="search-shell">
  <label for="query">Search orders</label>
  <input id="query" name="query" type="text" autocomplete="off">
  <button id="search" type="button">Search</button>
</div>
<p id="status" role="status"></p>
<ul id="results" role="list"></ul>
<script>
document.getElementById('search').onclick = async () => {
  const q = document.getElementById('query').value;
  const res = await fetch('/api/search', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({query: q, page: 0}),
  });
  const data = await res.json();
  const ul = document.getElementById('results');
  ul.replaceChildren();
  for (const row of (data.results || [])) {
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = row.label + ' (#' + row.id + ')';
    btn.dataset.orderId = String(row.id);
    li.appendChild(btn);
    ul.appendChild(li);
  }
  document.getElementById('status').textContent = 'Loaded ' + (data.results || []).length + ' rows';
};
</script>
</body>
</html>"""


def _make_site(order_id: int, *, search_delay: float = 0.0) -> _Site:
    def handler(
        method: str, path: str, body: bytes, headers: Mapping[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        del headers
        if method == "GET" and path == "/":
            return _html(_orders_page())
        if method == "POST" and path == "/api/search":
            if search_delay > 0:
                time.sleep(search_delay)
            payload = json.loads(body.decode("utf-8"))
            query = payload.get("query", "")
            return _json(
                {
                    "status": "ready",
                    "query": query,
                    "results": [{"id": order_id, "label": f"Order {query}"}],
                    "revision": 1,
                }
            )
        return 404, {"Content-Type": "text/plain"}, b"not found"

    return _Site(handler)


def _spec(label: str, origin: str, query: str, *, deadline_ms: int = 15000) -> BrowserSearchSpec:
    scope = Scope.model_validate(
        {
            "v": 1,
            "id": new_uuid4(),
            "account": "tenant-cu26",
            "roots": [],
            "origins": [origin],
            "windows": [],
            "policy_rev": 1,
        }
    )
    checks = (
        Check(
            reader="orders_search_reader",
            subject="orders:search",
            field="query",
            op=CheckOp.EQ,
            expected_slot="query",
        ),
        Check(
            reader="orders_search_reader",
            subject="orders:search",
            field="result_ids",
            op=CheckOp.EXISTS,
            expected_slot=None,
        ),
    )
    return BrowserSearchSpec(
        label=label,
        scope=scope,
        query=query,
        checks=checks,
        headless=True,
        deadline_ms=deadline_ms,
    )


def test_pause_before_first_step_blocks_until_resume_and_counts_against_deadline() -> None:
    async def scenario() -> None:
        with _make_site(101) as site:
            pair = BrowserPair()
            worker = pair.add_worker(_spec("pause-first", site.origin, "alpha"))
            assert worker.pause() is True
            assert worker.paused is True

            task = asyncio.create_task(worker.run())
            await asyncio.sleep(0.25)
            assert site.hits == (), "no request or dispatch may start while paused"
            assert worker.resume() is True
            assert worker.paused is False
            result = await task  # type: ignore[unreachable]
            assert result.status == "VERIFIED", result
            assert result.profile_clean is True

        # Deadline counts while paused before the first step.
        with _make_site(102) as site2:  # type: ignore[unreachable]
            pair2 = BrowserPair()
            worker2 = pair2.add_worker(
                _spec("pause-timeout", site2.origin, "alpha-to", deadline_ms=300)
            )
            assert worker2.pause() is True
            result2 = await worker2.run()
            assert result2.status == "FAILED"
            assert result2.error_code == "timeout"
            assert site2.hits == ()
            assert result2.profile_clean is True

    asyncio.run(scenario())


def test_pause_between_steps_resume_unchanged_and_changed_field() -> None:
    async def run_case(*, owner_edits_field: bool) -> tuple[Any, list[str]]:
        search_posts: list[str] = []

        def handler(
            method: str, path: str, body: bytes, headers: Mapping[str, str]
        ) -> tuple[int, dict[str, str], bytes]:
            del headers
            if method == "GET" and path == "/":
                return _html(_orders_page())
            if method == "POST" and path == "/api/search":
                payload = json.loads(body.decode("utf-8"))
                query = payload.get("query", "")
                search_posts.append(query)
                return _json(
                    {
                        "status": "ready",
                        "query": query,
                        "results": [{"id": 202, "label": "Order"}],
                        "revision": 1,
                    }
                )
            return 404, {"Content-Type": "text/plain"}, b"not found"

        with _Site(handler) as site:
            pair = BrowserPair()
            worker = pair.add_worker(_spec("pause-mid", site.origin, "beta"))

            original_dispatch = worker.driver.dispatch
            filled = asyncio.Event()

            async def wrapped_dispatch(intent: Any, permit: Any) -> Any:
                res = await original_dispatch(intent, permit)
                if intent.op.value == "fill":
                    assert worker.pause() is True
                    filled.set()
                return res

            worker.driver.dispatch = wrapped_dispatch  # type: ignore[method-assign]
            task = asyncio.create_task(worker.run())
            await asyncio.wait_for(filled.wait(), timeout=10.0)
            await asyncio.sleep(0.15)
            assert search_posts == [], "click must not fire while paused"
            assert worker.paused is True

            if owner_edits_field:
                page = worker.driver.session.page
                await page.locator("#query").fill("owner-edited")

            assert worker.resume() is True
            result = await asyncio.wait_for(task, timeout=15.0)
            return result, search_posts

    async def scenario() -> None:
        ok_res, ok_posts = await run_case(owner_edits_field=False)
        assert ok_res.status == "VERIFIED", ok_res
        assert ok_posts == ["beta"]
        assert ok_res.profile_clean is True

        changed_res, changed_posts = await run_case(owner_edits_field=True)
        assert changed_res.status == "FAILED", changed_res
        assert changed_res.error_code == "owner_changed"
        assert changed_posts == [], "worker must change nothing when owner edited field"
        assert changed_res.profile_clean is True

    asyncio.run(scenario())


def test_pause_during_wait_and_stop_while_paused_leaves_sibling_running() -> None:
    async def scenario() -> None:
        with _make_site(301) as site_a, _make_site(302) as site_b:
            controller = StopController()
            pair = BrowserPair(controller=controller)
            worker_a = pair.add_worker(_spec("worker-a", site_a.origin, "gamma"))
            worker_b = pair.add_worker(_spec("worker-b", site_b.origin, "delta"))

            original_observe = worker_a.driver.observe
            paused_during_obs = asyncio.Event()
            obs_calls = 0

            async def wrapped_observe(scope: Scope, deadline: int) -> Any:
                nonlocal obs_calls
                obs_calls += 1
                res = await original_observe(scope, deadline)
                if obs_calls == 1:
                    assert worker_a.pause() is True
                    paused_during_obs.set()
                return res

            worker_a.driver.observe = wrapped_observe  # type: ignore[method-assign]

            task_a = asyncio.create_task(worker_a.run())
            task_b = asyncio.create_task(worker_b.run())

            # Wait until A paused mid-run; B must still finish VERIFIED.
            await asyncio.wait_for(paused_during_obs.wait(), timeout=10.0)
            res_b = await asyncio.wait_for(task_b, timeout=15.0)
            assert res_b.status == "VERIFIED", res_b
            assert worker_a.paused is True

            # Stop A while paused; cleanup succeeds and pause() afterwards returns False.
            worker_a.stop(StopReason.OPERATOR)
            res_a = await asyncio.wait_for(task_a, timeout=10.0)
            assert res_a.status == "CANCELLED", res_a
            assert res_a.profile_clean is True
            assert worker_a.pause() is False, "stop must win over pause"

    asyncio.run(scenario())


def test_pause_revokes_issued_unsent_permit() -> None:
    async def scenario() -> None:
        with _make_site(401) as site:
            pair = BrowserPair()
            worker = pair.add_worker(_spec("permit-worker", site.origin, "eps"))

            original_dispatch = worker.driver.dispatch
            checked = False

            async def spy_dispatch(intent: Any, permit: Any) -> Any:
                nonlocal checked
                if not checked and intent.op.value == "fill":
                    checked = True
                    # Pause right before handoff -> permit must be revoked immediately!
                    assert worker.pause() is True
                    assert permit.revoked is True
                    res = await original_dispatch(intent, permit)
                    assert res.status.value != "OK"
                    # Now resume so the retry loop completes cleanly.
                    assert worker.resume() is True
                    return res
                return await original_dispatch(intent, permit)

            worker.driver.dispatch = spy_dispatch  # type: ignore[method-assign]
            result = await asyncio.wait_for(worker.run(), timeout=15.0)
            assert checked is True
            assert result.status == "VERIFIED", result
            assert result.profile_clean is True

    asyncio.run(scenario())


def test_owner_text_entered_before_the_fill_is_kept() -> None:
    async def scenario() -> None:
        with _make_site(402) as site:
            worker = BrowserPair().add_worker(_spec("early-edit", site.origin, "eps"))
            original_dispatch = worker.driver.dispatch

            async def dispatch(intent: Any, permit: Any) -> Any:
                assert intent.op.value == "fill" and worker.pause() is True
                res = await original_dispatch(intent, permit)
                field = worker.driver.session.page.locator("#query")
                await field.fill("owner text")
                assert worker.resume() is True
                kept.append(field)
                return res

            kept: list[Any] = []
            worker.driver.dispatch = dispatch  # type: ignore[method-assign]
            result = await asyncio.wait_for(worker.run(), timeout=15.0)
            assert (result.status, result.error_code) == ("FAILED", "owner_changed")
            assert len(kept) == 1, "the fill must not be sent again"

    asyncio.run(scenario())


def test_step_with_unknown_outcome_is_not_repeated_after_a_pause() -> None:
    async def scenario() -> None:
        with _make_site(403) as site:
            worker = BrowserPair().add_worker(_spec("unknown-click", site.origin, "eps"))
            original_dispatch = worker.driver.dispatch
            clicks = 0

            async def dispatch(intent: Any, permit: Any) -> Any:
                nonlocal clicks
                res = await original_dispatch(intent, permit)
                if intent.op.value != "click":
                    return res
                clicks += 1
                worker.pause()
                worker.resume()
                return res.model_copy(
                    update={
                        "status": ResultStatus.UNKNOWN,
                        "code": ErrorCode.TIMEOUT,
                        "effect": ResultEffect.POSSIBLE,
                    }
                )

            worker.driver.dispatch = dispatch  # type: ignore[method-assign]
            result = await asyncio.wait_for(worker.run(), timeout=15.0)
            assert result.status == "FAILED", result
            assert clicks == 1

    asyncio.run(scenario())
