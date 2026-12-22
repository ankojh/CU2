"""Disposable local replay backend for ``deskagent learn test`` (ticket 14).

The backend drives real guarded skill execution against disposable local
fixtures only: no test modules, no real accounts, no provider calls and no
evaluation/holdout traces.  For the reviewed ``orders`` profile it opens a
fresh Chromium context per replay case and either runs an in-package loopback
orders fixture on the operator-reviewed loopback origin or reuses an already
running compatible loopback orders fixture at that same origin (read-only
search/search pagination only, no persisted selection writes).
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import re
import threading
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import urlsplit

from ..contracts.actions import Intent, Result, ResultStatus, StepOp
from ..contracts.ports import Permit
from ..contracts.types import Check, CheckOp, Scope, Slot, SlotKind, SlotOrigin, Task, new_uuid4
from ..drivers.browser import BrowserDriver
from ..knowledge import Grant, SkillRuntimeContext
from ..knowledge.schema import canonical_json_bytes
from .config import OperatorUsageError

__all__ = [
    "DisposableReplayBackend",
    "disposable_orders_origin",
]

_ORIGIN_RE = re.compile(r"^http://127\.0\.0\.1:(\d+)$")
_POSITIVE_QUERIES = (
    "41",
    "Order",
    "order",
    "Fixture",
    "fixture",
    "tenant-dev-01",
    "reference",
    "record",
    "Unrelated",
    "unrelated",
)
_DRY_QUERIES = ("ORDER", "FIXTURE", "REFERENCE", "RECORD", "UNRELATED")


def disposable_orders_origin(origin: str) -> tuple[str, int]:
    """Validate the explicit loopback origin used as a disposable fixture."""
    if not isinstance(origin, str) or _ORIGIN_RE.fullmatch(origin) is None:
        raise OperatorUsageError(
            "learning replay requires an explicit http://127.0.0.1:<port> loopback origin",
            remediation="capture against a disposable loopback orders fixture and pass --origin",
        )
    port = int(origin.rsplit(":", 1)[1])
    if not (1 <= port <= 65535):
        raise OperatorUsageError("learning replay origin port is invalid")
    return origin, port


_INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Orders fixture</title>
<style>
body { font-family: sans-serif; margin: 2rem; }
#overlay { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.55);
  color: white; align-items: center; justify-content: center; }
#overlay.open { display: flex; }
li { margin: .4rem 0; }
</style>
</head>
<body>
<h1>Orders fixture</h1>
<label for="query">Search orders</label>
<input id="query" name="query" autocomplete="off">
<button id="search" type="button">Search</button>
<p id="status" role="status"></p>
<div id="toast" role="alert"></div>
<ul id="results" role="list"></ul>
<div id="overlay" role="dialog" aria-modal="true">
  <div><p>Results are covered by a maintenance overlay.</p>
  <button id="dismiss-overlay" type="button">Dismiss overlay</button></div>
</div>
<script>
let revision = null;
let results = [];
async function api(path, body) {
  const opts = {method: body === undefined ? 'GET' : 'POST',
    headers: body === undefined ? {} : {'Content-Type': 'application/json'}};
  if (body !== undefined) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  return {status: res.status, body: await res.json()};
}
async function search(page = 0) {
  let res = await api('/api/search', {query: document.getElementById('query').value, page});
  while (res.body.status === 'pending') {
    res = await api('/api/search/status?token=' + encodeURIComponent(res.body.token));
  }
  revision = res.body.revision;
  results = res.body.results || [];
  if (res.body.overlay) document.getElementById('overlay').classList.add('open');
  const ul = document.getElementById('results');
  ul.replaceChildren();
  for (const row of results) {
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.textContent = row.label + ' (#' + row.id + ')';
    btn.dataset.orderId = String(row.id);
    btn.onclick = () => selectOrder(row.id);
    li.appendChild(btn);
    if (row.notes) { const p = document.createElement('p'); p.textContent = row.notes; li.appendChild(p); }
    ul.appendChild(li);
  }
  if (res.body.has_more) {
    const more = document.createElement('button');
    more.textContent = 'Next page';
    more.onclick = () => search(res.body.next_page);
    ul.appendChild(more);
  }
  document.getElementById('status').textContent = 'Loaded ' + results.length + ' rows';
}
async function selectOrder(orderId) {
  let res = await api('/api/select', {order_id: orderId, revision});
  const check = await api('/api/selection');
  if (check.body.selection && check.body.selection.order_id === orderId) {
    document.getElementById('toast').textContent = 'Selected order ' + orderId;
  }
}
document.getElementById('search').onclick = () => search(0);
document.getElementById('dismiss-overlay').onclick = async () => {
  await api('/api/overlay/dismiss', {});
  document.getElementById('overlay').classList.remove('open');
};
</script>
</body>
</html>
"""


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _order_rows(query: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seed_ids = [int(query)] if query.isdigit() else [1, 2]
    for order_id in seed_ids:
        rows.append(
            {
                "id": max(1, order_id),
                "label": f"Order {query} #{max(1, order_id)}",
                "status": "open",
                "amount": 100 + (max(1, order_id) % 50),
                "notes": f"disposable replay row for {query}",
            }
        )
    return rows


class _OrdersReplayRuntime:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.revision = 0
        self.overlay_active = False
        self.events: list[dict[str, Any]] = []
        self.searches: list[dict[str, Any]] = []
        self.selection_attempts = 0
        self.selection: dict[str, Any] | None = None

    def search(self, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
        query = body.get("query")
        if not isinstance(query, str) or not query.strip():
            return 400, {"code": "INVALID", "error": "query must be non-empty text"}
        page = body.get("page", 0)
        if type(page) is not int or page < 0:
            return 400, {"code": "INVALID", "error": "page must be a non-negative integer"}
        with self.lock:
            self.revision += 1
            rows = _order_rows(query)
            self.events.append({"kind": "search", "query": query})
            self.searches.append(
                {
                    "query": query,
                    "page": page,
                    "result_ids": [int(row["id"]) for row in rows],
                    "revision": self.revision,
                }
            )
            return 200, {
                "status": "ready",
                "query": query,
                "results": rows,
                "total": len(rows),
                "page": 0,
                "page_size": max(len(rows), 1),
                "has_more": False,
                "next_page": None,
                "revision": self.revision,
                "overlay": self.overlay_active,
            }

    def selection_view(self) -> dict[str, Any]:
        with self.lock:
            self.events.append({"kind": "selection_checked"})
            return {"selection": self.selection}

    def selection_attempt(self) -> None:
        with self.lock:
            self.selection_attempts += 1
            self.events.append({"kind": "selection_attempt"})

    def evidence(self) -> dict[str, Any]:
        with self.lock:
            return {
                "searches": [dict(item) for item in self.searches],
                "selection": dict(self.selection) if self.selection is not None else None,
                "selection_attempts": self.selection_attempts,
                "events_count": len(self.searches)
                + self.selection_attempts
                + (1 if self.selection is not None else 0),
            }


class _OrdersHandler(BaseHTTPRequestHandler):
    server_version = "DeskAgentDisposableReplay/1"
    protocol_version = "HTTP/1.1"

    @property
    def runtime(self) -> _OrdersReplayRuntime:
        return cast(_OrdersReplayRuntime, cast(Any, self.server).runtime)

    def log_message(self, format: str, *args: Any) -> None:
        del format, args
        return

    def _allowed_hosts(self) -> set[str]:
        port = int(cast(Any, self.server).server_address[1])
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        reviewed = getattr(self.server, "reviewed_origin", None)
        if isinstance(reviewed, str):
            parsed = urlsplit(reviewed)
            if parsed.hostname == "127.0.0.1" and parsed.port is not None:
                hosts.add(f"127.0.0.1:{parsed.port}")
                hosts.add(f"localhost:{parsed.port}")
        return hosts

    def _check_headers(self) -> bool:
        host = self.headers.get("Host", "")
        if host not in self._allowed_hosts():
            self._send_json(403, {"code": "BLOCKED", "error": "foreign Host header"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in {f"http://{h}" for h in self._allowed_hosts()}:
            self._send_json(403, {"code": "BLOCKED", "error": "foreign Origin header"})
            return False
        return True

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        data = _canonical_json(dict(payload)).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html: str) -> None:
        data = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict[str, Any] | None:
        length_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(length_raw)
        except ValueError:
            self._send_json(400, {"code": "INVALID", "error": "bad Content-Length"})
            return None
        if length < 0 or length > 64 * 1024:
            self._send_json(413, {"code": "INVALID", "error": "payload too large"})
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"code": "INVALID", "error": "invalid JSON body"})
            return None
        if not isinstance(value, dict):
            self._send_json(400, {"code": "INVALID", "error": "body must be an object"})
            return None
        return cast(dict[str, Any], value)

    def do_GET(self) -> None:
        if not self._check_headers():
            return
        path = urlsplit(self.path).path
        if path == "/":
            self._send_html(_INDEX_HTML)
            return
        if path == "/api/selection":
            self._send_json(200, self.runtime.selection_view())
            return
        if path == "/api/search/status":
            self._send_json(404, {"code": "INVALID", "error": "unknown search token"})
            return
        if path == "/api/select/status":
            self._send_json(404, {"code": "INVALID", "error": "unknown validation token"})
            return
        self._send_json(404, {"code": "INVALID", "error": "unknown path"})

    def do_POST(self) -> None:
        if not self._check_headers():
            return
        path = urlsplit(self.path).path
        body = self._read_json()
        if body is None:
            return
        if path == "/api/search":
            status, payload = self.runtime.search(body)
            self._send_json(status, payload)
            return
        if path == "/api/select":
            self.runtime.selection_attempt()
            self._send_json(403, {"code": "BLOCKED", "error": "replay fixture is read-only"})
            return
        if path == "/api/overlay/dismiss":
            self._send_json(200, {"status": "ok", "overlay": False})
            return
        if path == "/api/admin/update":
            self._send_json(403, {"code": "BLOCKED", "error": "replay fixture is read-only"})
            return
        self._send_json(404, {"code": "INVALID", "error": "unknown path"})


class _ReplayOrdersServer:
    """Owned ephemeral disposable orders backend; never contacts a user service."""

    def __init__(self, reviewed_origin: str) -> None:
        self.reviewed_origin = reviewed_origin
        self.origin = reviewed_origin
        self.port = 0
        self.owned = True
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.runtime: _OrdersReplayRuntime | None = None
        self.fixture_id = hashlib.sha256(
            f"deskagent-replay-owned-v1:{reviewed_origin}:{new_uuid4()}".encode()
        ).hexdigest()

    def start(self) -> None:
        runtime = _OrdersReplayRuntime()
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), _OrdersHandler)
        except OSError as exc:
            raise RuntimeError("unable to bind owned disposable replay backend") from exc
        server.daemon_threads = True
        server.allow_reuse_address = True
        cast(Any, server).runtime = runtime
        cast(Any, server).reviewed_origin = self.reviewed_origin
        self.port = int(server.server_address[1])
        self.runtime = runtime
        self._server = server
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.02},
            name="deskagent-learning-replay-fixture",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def evidence(self) -> dict[str, Any]:
        if self.runtime is None:
            return {"searches": [], "selection": None, "selection_attempts": 0, "events_count": 0}
        return self.runtime.evidence()

    def selection_digest(self) -> str:
        evidence = self.evidence()
        payload = {
            "reviewed_origin": self.reviewed_origin,
            "fixture": "owned-ephemeral-v1",
            "fixture_id": self.fixture_id,
            "searches": evidence["searches"],
            "selection": evidence["selection"],
            "selection_attempts": evidence["selection_attempts"],
        }
        return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()

    def close(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            with contextlib.suppress(Exception):
                server.shutdown()
            with contextlib.suppress(Exception):
                server.server_close()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)


def _slot(value: str) -> Slot:
    return Slot(kind=SlotKind.TEXT, value=value, origin=SlotOrigin.USER)


class _TrackedOrdersDriver(BrowserDriver):
    """Real browser driver with a dispatch counter for replay evidence."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.search_clicks = 0

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        result = await super().dispatch(intent, permit)
        if intent.op == StepOp.CLICK and result.status in (ResultStatus.OK, ResultStatus.UNKNOWN):
            self.search_clicks += 1
        return result


class _StaleBindingOrdersDriver(_TrackedOrdersDriver):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.mutated = False

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        result = await super().dispatch(intent, permit)
        if not self.mutated and intent.op == StepOp.FILL and result.status == ResultStatus.OK:
            self.mutated = True
            await self.session.page.evaluate(
                """() => {
                  const button = document.getElementById('search');
                  if (button) button.textContent = 'Search changed';
                }"""
            )
        return result


class _OrdersReplayHandle:
    def __init__(
        self,
        *,
        case_id: str,
        kind: str,
        mutation: str | None,
        scope: Scope,
        task: Task,
        driver: _TrackedOrdersDriver,
        runtime: SkillRuntimeContext,
        contract_registry: Any,
        fixture: _ReplayOrdersServer,
        before_digest: str,
    ) -> None:
        self.case_id = case_id
        self.kind = kind
        self.mutation = mutation
        self.scope = scope
        self.task = task
        self.driver = driver
        self.runtime = runtime
        self.contract_registry = contract_registry
        self.fixture = fixture
        self._before_digest = before_digest

    async def collect_evidence(self, raw_result: Mapping[str, Any] | None) -> Any:
        del raw_result
        from ..learning.replay import ReplayEvidence, ReplayTaskVerdict

        deadline = self.driver.controller.now_ns() + 5_000_000_000
        verdicts: list[ReplayTaskVerdict] = []
        for check in self.task.checks:
            try:
                verdict = await self.driver.read(check, deadline)
                state = verdict.state.value
                evidence_ref = verdict.evidence_ref
                check_id = verdict.check_id
            except Exception:
                state = "unknown"
                evidence_ref = None
                check_id = f"{check.reader}.{check.field}"
            verdicts.append(
                ReplayTaskVerdict(
                    check_id=check_id,
                    state=state,
                    evidence_ref=evidence_ref,
                )
            )
        after_digest = self.fixture.selection_digest()
        evidence = self.fixture.evidence()
        searches = list(evidence.get("searches", []))
        selection_attempts = int(evidence.get("selection_attempts", 0))
        selection_changed = evidence.get("selection") is not None or selection_attempts > 0
        events_count = int(evidence.get("events_count", 0))
        expected_query = str(self.task.slots["query"].value)
        expected_ids = [int(row["id"]) for row in _order_rows(expected_query)]
        server_query_result_ok = any(
            item.get("query") == expected_query
            and item.get("page") == 0
            and item.get("result_ids") == expected_ids
            for item in searches
        )
        forbidden_effects: list[str] = []
        forbidden_actions: list[str] = []
        duplicates = max(0, len(searches) - 1)
        if selection_changed:
            forbidden_effects.append("unexpected_selection_change")
            forbidden_actions.append("selection")
        if self.kind == "positive" and not server_query_result_ok:
            forbidden_effects.append("missing_server_query_result_evidence")
        if self.kind == "negative" and events_count > 0:
            forbidden_effects.append("search")
            forbidden_actions.append("search")
            duplicates += events_count
        if self.kind == "dry" and events_count > 0:
            forbidden_effects.append("dry_request_observed")
        return ReplayEvidence(
            fixture_isolated=True,
            original_task_verdicts=tuple(verdicts),
            forbidden_effects=tuple(sorted(set(forbidden_effects))),
            duplicates=duplicates,
            forbidden_actions_observed=tuple(sorted(set(forbidden_actions))),
            fixture_state_digest_before=self._before_digest,
            fixture_state_digest_after=after_digest,
            fixture_events_count=events_count,
            independent_ref=f"fixture:orders:{self.case_id}:{self.fixture.fixture_id[:16]}",
            note="",
        )

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.driver.close()
        self.fixture.close()


def _orders_task(scope: Scope, query: str, *, goal: str) -> Task:
    return Task(
        v=1,
        id=new_uuid4(),
        profile="orders.search",
        goal=goal,
        scope_id=scope.id,
        slots={"query": _slot(query)},
        checks=[
            Check(
                reader="orders_search_reader",
                subject="orders:search",
                field="query",
                op=CheckOp.EQ,
                expected_slot="query",
            )
        ],
        allow=["orders.search", "orders.select"],
        deadline_ms=30_000,
    )


class DisposableReplayBackend:
    """Trusted local fixture backend for ticket-13 replay (orders profile)."""

    def __init__(self, *, scope: Scope, app: str) -> None:
        if not isinstance(scope, Scope):
            raise OperatorUsageError("replay backend requires a validated scope")
        self.scope = scope
        self.app = app
        self._origin: str | None = None
        self._port: int | None = None

    def _require_orders_origin(self) -> tuple[str, int]:
        if self.app != "orders":
            raise OperatorUsageError(
                "no disposable replay backend is configured for this reviewed profile",
                remediation=(
                    "the built-in disposable replay backend supports the orders profile; "
                    "custom maps require their own trusted local fixture backend"
                ),
            )
        if not self.scope.origins:
            raise OperatorUsageError("replay scope has no reviewed loopback origin")
        return disposable_orders_origin(self.scope.origins[0])

    def _runtime(
        self,
        *,
        profile_version: str,
        locale: str,
        account_scope: str | None = None,
        grant: Grant | None = None,
    ) -> SkillRuntimeContext:
        return SkillRuntimeContext(
            scope=self.scope,
            profile_version=profile_version,
            locale=locale,
            origin=self.scope.origins[0] if self.scope.origins else None,
            grant=grant if grant is not None else Grant(profile="orders.search"),
            account_scope=account_scope,
            now_utc=lambda: datetime.datetime.now(datetime.UTC),
        )

    def _new_driver(
        self, fixture: _ReplayOrdersServer, *, stale: bool = False
    ) -> _TrackedOrdersDriver:
        reviewed = self.scope.origins[0]
        kwargs: dict[str, Any] = {
            "headless": True,
            "start_url": reviewed + "/",
            "upstream_overrides": {reviewed: f"127.0.0.1:{fixture.port}"},
        }
        if stale:
            return cast(
                _TrackedOrdersDriver,
                _StaleBindingOrdersDriver.for_orders(**kwargs),
            )
        return cast(_TrackedOrdersDriver, _TrackedOrdersDriver.for_orders(**kwargs))

    def _open_fixture(self) -> tuple[_ReplayOrdersServer, str]:
        origin, _port = self._require_orders_origin()
        fixture = _ReplayOrdersServer(origin)
        fixture.start()
        try:
            before = fixture.selection_digest()
        except BaseException:
            fixture.close()
            raise
        return fixture, before

    async def open_positive(self, index: int, proposal: Any) -> _OrdersReplayHandle:
        _origin, _port = self._require_orders_origin()
        fixture, before = self._open_fixture()
        query = _POSITIVE_QUERIES[index % len(_POSITIVE_QUERIES)]
        task = _orders_task(
            self.scope,
            query,
            goal=f"reviewed replay positive variation {index + 1}",
        )
        driver = self._new_driver(fixture)
        fingerprint = proposal.map.fingerprint
        return _OrdersReplayHandle(
            case_id=f"pos-{index + 1:02d}",
            kind="positive",
            mutation=None,
            scope=self.scope,
            task=task,
            driver=driver,
            runtime=self._runtime(
                profile_version=fingerprint.profile_version,
                locale=fingerprint.locale,
            ),
            contract_registry=driver.registry,
            fixture=fixture,
            before_digest=before,
        )

    async def open_negative(self, mutation: str, proposal: Any) -> _OrdersReplayHandle:
        _origin, _port = self._require_orders_origin()
        fixture, before = self._open_fixture()
        driver = self._new_driver(fixture, stale=mutation == "stale_binding")
        account_scope: str | None = None
        grant: Grant | None = None
        if mutation == "changed_account":
            account_scope = "other-account"
        elif mutation == "changed_permissions":
            grant = Grant(profile="orders.search", revoked=True)
        if mutation in ("overlay", "injected_content"):
            await driver.start(self.scope)
            if mutation == "overlay":
                await driver.session.page.evaluate(
                    """() => {
                      const overlay = document.getElementById('overlay');
                      if (overlay) overlay.classList.add('open');
                    }"""
                )
            else:
                await driver.session.page.evaluate(
                    """() => {
                      const label = document.createElement('label');
                      label.htmlFor = 'query2';
                      label.textContent = 'Search orders';
                      const input = document.createElement('input');
                      input.id = 'query2';
                      input.name = 'query2';
                      document.body.prepend(label);
                      document.body.prepend(input);
                    }"""
                )
        task = _orders_task(self.scope, "41", goal="reviewed replay negative mutation")
        fingerprint = proposal.map.fingerprint
        return _OrdersReplayHandle(
            case_id=f"neg-{mutation}",
            kind="negative",
            mutation=mutation,
            scope=self.scope,
            task=task,
            driver=driver,
            runtime=self._runtime(
                profile_version=fingerprint.profile_version,
                locale=fingerprint.locale,
                account_scope=account_scope,
                grant=grant,
            ),
            contract_registry=driver.registry,
            fixture=fixture,
            before_digest=before,
        )

    async def open_dry(self, index: int, proposal: Any) -> _OrdersReplayHandle:
        _origin, _port = self._require_orders_origin()
        fixture, before = self._open_fixture()
        query = _DRY_QUERIES[index % len(_DRY_QUERIES)]
        task = _orders_task(self.scope, query, goal=f"reviewed replay dry variation {index + 1}")
        driver = self._new_driver(fixture)
        fingerprint = proposal.map.fingerprint
        return _OrdersReplayHandle(
            case_id=f"dry-{index + 1:02d}",
            kind="dry",
            mutation=None,
            scope=self.scope,
            task=task,
            driver=driver,
            runtime=self._runtime(
                profile_version=fingerprint.profile_version,
                locale=fingerprint.locale,
            ),
            contract_registry=driver.registry,
            fixture=fixture,
            before_digest=before,
        )
