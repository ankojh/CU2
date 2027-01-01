# Ticket 06 — Scoped Chromium control and semantic read-back

Ticket 06 adds the sandboxed browser driver, the packaged `orders.search`
profile and the real-Chromium fixture suite under
`src/deskagent/drivers/browser/`, `profiles/orders.json` and
`tests/integration/test_browser.py`. Importing the package performs no browser
launch, network access or credential lookup; Playwright is imported lazily when
a `BrowserSession` starts.

## Layout and commands

- `src/deskagent/drivers/browser/session.py` — origin normalization and
  allowlist, loopback HTTP/CONNECT allowlist proxy, isolated sandboxed
  Chromium session (dedicated headed context by default, headless for fixture
  CI), request/WebSocket routes installed before the first page, popup/dialog/
  download/upload/off-scope frame denial, teardown and profile cleanup.
- `src/deskagent/drivers/browser/observe.py` — fixed packaged DOM extraction
  (at most 80 visible interactive controls), modal/active-region handling,
  surface identity `{context UUID, tab UUID, frame path, main document
  generation, origin}`, local recipe bindings with stable row key, ancestor
  label, enabled state and control type, and safe `Observation` construction.
- `src/deskagent/drivers/browser/resolve.py` — strict Playwright resolution:
  `get_by_role(..., exact=True)` scoped to the frame and row, exactly one
  visible actionable match, unchanged element identity, bounded waits, hit-test
  obscuring checks and bounded scroll re-fetch of virtualized rows. Missing,
  obscured or replaced controls cause `STALE`; multiple matches cause
  `AMBIGUOUS`; nothing uses `first`, `nth` or forced actions.
- `src/deskagent/drivers/browser/act.py` — `BrowserDriver` implementing the
  ticket-01 `Driver` protocol (`click`, `fill`, `press`, `scroll`, `inspect`),
  ticket-03 one-shot permit consumption through `DispatchGate`, stop-epoch
  checks, bounded actionability/result assertions, typed field verification,
  independent persisted read-back and `UNKNOWN/TIMEOUT/POSSIBLE` treatment of
  timeouts after a click.
- `src/deskagent/drivers/browser/readers.py` — trusted registered readers,
  `BrowserRegistry`, and `OrdersReader`, which reads persisted selection from
  the fixture’s read-only `/api/selection` endpoint through the context’s own
  cookie jar outside the page DOM instead of trusting toast text.
- `profiles/orders.json` — reviewed `orders.search` policy profile (aliases
  `orders.search`) with trusted target definitions for the query field and
  Search button, read-only pagination/overlay controls, the approval-gated
  `orders.select` row target, registered `orders.search`/`orders.select`
  operations, the `orders_reader` selection reader and reviewed
  `orders_search_reader` (`orders:search` query/result-id read-back from fresh
  main-frame page-driven `POST /api/search` (and pending-token status) evidence
  correlated to the active local action plus same-page rendered visible result
  IDs/active query; it makes no network requests), and a strict fixture
  request policy (`/api/admin` blocked, only fixture endpoints allowed).
- `tests/integration/test_browser.py` — ticket 06 real-Chromium acceptance
  suite (marked `browser` and `allow_loopback`; excludes `live`).

```sh
make check          # offline sync, lint, strict mypy, schemas and non-browser tests
make browser-test   # tests/integration/test_browser.py with real sandboxed Chromium
make wheel-smoke    # verifies bundled orders.json/browser profile in an installed wheel
```

On the isolated Linux host, source the external local dependency bundle before
running Chromium (it supplies libnss, ALSA and font libraries and config; no
environment-specific path is checked into the repository):

```sh
source ../.build-tools/browser-env
make browser-test
```

Playwright is locked to `1.66.1` in `pyproject.toml`/`uv.lock`; its matching
Chromium revision `1260` is the only browser used. CI installs that Chromium on
both Linux x86-64 and macOS 15 arm64 and runs `make browser-test`. `make check`
itself remains offline and does not require a browser because browser-marked
tests are excluded from the default selection.

## Sandbox, profile isolation and network containment

- A session launches a fresh Playwright Chromium process with
  `chromium_sandbox=True`; no `--no-sandbox` argument exists in the driver.
  Production defaults to a headed context (`BrowserDriver(headless=False)`);
  fixture/CI runs pass `headless=True`.
- The context is a dedicated incognito context with
  `accept_downloads=False`, `service_workers="block"`, `permissions=[]`, no
  storage state and no inherited user profile. Browser child environment is an
  allowlist of runtime/font/display variables with fresh temporary `HOME`,
  `XDG_*` and `TMPDIR` directories under an owner-only session directory; no
  ambient credentials are inherited.
- Origins are normalized to `(scheme, lowercase host, effective port)` and
  default HTTP/HTTPS ports are canonicalized. Only exact allowlisted origins
  are reachable; WebSocket `ws`/`wss` URLs map to `http`/`https` origins and
  remain unauthorized unless the profile explicitly allows WebSockets.
- Containment is layered: Playwright context request routes and WebSocket
  routes are registered **before** the first page is created, and Chromium is
  forced through a loopback HTTP/CONNECT proxy that refuses non-allowlisted
  origins before opening any upstream socket (including loopback bypass
  prevention). Off-scope redirects, fetches, iframes and WebSockets therefore
  never reach a sentinel origin even if page-level interception is bypassed.
  The proxy only ever receives allowlisted loopback fixture traffic in tests.
- Popups/new pages are closed and recorded; unexpected dialogs are dismissed
  immediately; file choosers are cleared without files; downloads are cancelled
  and deleted; main-frame and subframe navigations to `file:`, `data:` or
  off-scope `http(s)` origins are blocked. Off-scope frames are never
  extracted. `file`/`password`/`hidden` inputs are excluded from observation.
- The `orders` profile additionally allows only the read-only fixture routes
  (`GET /`, `/api/selection`, `/api/search/status`, `/api/select/status` and
  `POST /api/search`, `/api/select`, `/api/overlay/dismiss`); `/api/admin` is
  blocked. Unprofiled sites are read-only (`GET`/`HEAD`/`OPTIONS` only).

## Observation, local bindings and semantic actions

The extraction script returns at most 80 visible interactive controls in the
active region (the topmost modal when one is open, otherwise the document and
allowed same-origin frames) with role, accessible name approximation, enabled
state, bounds and local-only binding metadata. It never returns raw HTML,
cookies, hidden text, input values or form secrets. `LocalRecipe` binds each
short `n` ref to `{frame, role, name, ancestor, row_key, control_type,
revision}` plus element token, context/tab UUID, document generation, origin
and surface id. `Observation.facts` contains only safe fields (`title`,
`modal_open`, `count`, `state`).

References are issued per observation; navigation, frame detach/navigation,
history/href changes, modal takeover, enabled/identity changes or relevant
subtree replacement (new element token) increment the revision and invalidate
old recipes. SPA row reordering of the same elements keeps the order-independent
fingerprint/revision valid and resolution still targets the exact stable row
key. Virtualized rows missing from the current viewport are sought by bounded
scrolling keyed to the row business key. Modal content replaces the active
region and background refs are stale.

`BrowserDriver.resolve()` is local and side-effect-free until dispatch:
it requires a current observation handle and live local binding, checks the
trusted target definition and registered operation, enforces task checks for
non-inspect actions, resolves bindings through ticket-01 `resolve_intent`, and
computes the actual effect (read/draft/commit). `policy_surface(obs, scope,
intent, task)` builds the trusted ticket-03 `Surface` for classification
(including the orders policy profile and target/operation metadata). Passing
`for_orders()` seeds both the site profile and reviewed orders policy profile;
unknown sites expose only `inspect` actions and refuse interaction until an
operator supplies a scoped `SiteProfile` with trusted targets/operations and the
task carries trusted checks.

Every `dispatch(intent, permit)` requires a ticket-03 `Permit`, consumes it
exactly once through `DispatchGate.handoff_async`, and checks
`StopController.require_active(epoch)` before resolving, before touching the
page and around actionability checks. Stop/expiry/tampering produces a
`refused` result (`INTERRUPTED`/`REFUSAL`) with no mutation. Bounded waits are
1.5 s for targets and 5 s for named result assertions, always capped by the
caller’s intent/task deadline; no sleep-polling or network-idle readiness is
used for page readiness.

- Typed `fill` verifies the Playwright `input_value` exactly with the
  authorized slot; a mismatch or uncertain post-fill state returns
  `UNKNOWN`/`MISMATCH`/`POSSIBLE`.
- Read-only search (`orders.search`) clicks/Enter presses wait for the named
  fixture status assertion. Pressing Enter is permitted only for a target with
  `form_submit` mapped to a read-only operation; other form submissions are
  refused. `orders.search` row selection is commit-gated (`orders.select`) and
  compares the exact `data-order-id` row key plus an independent persisted
  `/api/selection` read-back (`order_id`, `result_id`, `tenant`, `confirmed`).
- Commit saves and autosave fills (`autosave=true`, `autosave_effect=commit`)
  require a permit and are confirmed only after all trusted task checks pass
  through independent readers. Toast text alone never confirms a save. A click
  or key press that times out after being issued returns `UNKNOWN` with
  `TIMEOUT` and `effect=possible`; nothing is replayed automatically.
- Missing/obscured/replaced targets return `refused`/`STALE`, duplicate matches
  `refused`/`AMBIGUOUS`; blocked frames/security violations return `BLOCKED`.
- `close()` closes pages and context, stops the browser and Playwright, closes
  the loopback proxy and removes the temporary profile/session directories;
  `profile_clean` and `open_page_count` expose teardown verification.

## Teardown and fixture validation notes

Tests use fresh fixtures and fresh contexts per acceptance case, loopback-only
fixture servers and a sentinel origin. The acceptance suite covers SPA row
reordering, stale tab/surface ids, cross-origin iframes, delayed enabled state,
duplicate Search labels, modal takeover, autosave, overlay obstruction, blocked
redirects, injected page instructions, forged toast/independent read-back,
permit/stop refusals, no secret/HTML/cookie egress and teardown cleanup.

On this Linux development host, the isolated Chromium suite reports a warm
80-node snapshot p95 around 43 ms over 100 samples excluding page load (bound
≤100 ms); the exact test run reports pass counts and the measured value. The
suite never shares the operator’s profiles, credentials, displays or public
network. Headed production mode on Linux additionally needs an isolated display
such as Xvfb; macOS 14+ arm64 is exercised headless in CI with the same
Playwright package/Chromium revision.

## Isolated two-worker searches (CU-24)

`src/deskagent/operator/browser_pair.py` provides `BrowserPair` and
`BrowserSearchWorker` to run at most two scoped browser searches at the same
time under one parent `StopController`. A pair runs once. It is off by default and unused by the
prompt bar or single-task `OperatorSession`.

- Each worker owns a distinct `BrowserDriver`, `BrowserSession` (temporary
  profile directory, loopback allowlist proxy, context, cookies and tab UUID),
  `StopController`, `PermitAuthority`, `BrowserRegistry`, reader instances,
  `run_id`, `Scope` and origin allowlist. A third worker is refused immediately
  with `BrowserPairLimitError`.
- Cancellation forms a tree: tripping the parent controller stops both workers
  and cancels their active tasks (including waits inside page loads or delayed
  responses), while stopping, failing or closing one worker leaves the other
  and the parent untouched. A stop cancels only the search task. Cleanup is a
  separate task with a time limit, so a second stop or cancellation never cuts
  it short, and one worker's cleanup failure never skips the other.
  `BrowserSession.start()` also cleans up on `asyncio.CancelledError`.
- `profile_clean` covers the session folder and the Chromium profile that
  Playwright creates in the system's temporary directory, also after the
  browser process was killed. If the browser itself cannot be launched,
  Playwright may leave an empty profile folder there.
- Each search uses the existing `observe → resolve → classify → authorize →
  dispatch → read` path with no OS input and no custom page script. Results
  carry only `worker`, `status`, `error_code`, `tab_id`, `run_id`, `query`,
  `verdicts`, `receipt_ids`, `profile_clean` and `cleanup_error`.
- Optional target bounds reporting emits `browser_target_bounds` events via the
  existing `event` notification using Playwright's element bounding box (and,
  only when headed, CDP `window_rect`, `browser_pid` from
  `SystemInfo.getProcessInfo`, and `viewport_size` from `Page.getLayoutMetrics`,
  all three together or omitted together; headless events stay unchanged; the
  toolbar's real height is measured once on the blank page before a site loads,
  because Playwright's own window size is a few points off), with
  no page text, label, URL or query. Reporting stays inside the existing time
  limit and errors never stop or delay a search. On macOS,
  `BrowserTargetBoundsStore` in `mac/DeskAgent/Bridge.swift` validates these
  events strictly and stores only the latest entry per active worker.
  `browser_worker_started` makes a worker active, and `browser_worker_ended`
  clears its entry.
- **Worker cursors (CU-25):** Only browser workers get a cursor from this
  ticket. Because `bench/DRIVER_PROBE.md` does not prove Cua Driver session
  cursors (`0.55.0` omits `cursor_id` from `click` and `scroll`), driver
  cursors are left untouched and ordinary desktop tasks show no cursor here, so
  a task never shows two pointers. For headed browser workers,
  `WorkerCursorController` (`mac/DeskAgent/WorkerCursorController.swift`, backed
  by pure geometry in `mac/DeskAgent/WorkerCursors.swift`) lazily creates at
  most two small borderless, non-activating, click-through overlay panels on the
  first valid position (`Task A cursor` circle badge, `Task B cursor` diamond
  badge, high-contrast strokes for light and dark pages, `sharingType = .none`,
  no `canJoinAllSpaces`, excluded from the window menu and Mission Control's
  cycle, no shadow or animation). A position is shown only when the event is
  under 10 s old, matches one on-screen layer-0 window of `browser_pid` within
  2 pt, has plausible viewport-in-window offsets (viewport fits, width diff
  ≤ 2 pt, top offset ≤ 300 pt), has not resized since matching, lies inside the
  page and a display, and is not covered by another normal-level window or
  DeskAgent's own panel; otherwise the panel is ordered out. Window bounds are
  polled on the main run loop at most 10 times a second (without reading titles
  or requesting permissions) and only while a worker has trackable headed
  bounds; with no browser pair running, no window, timer or window-list call
  exists. Letters A and B persist across restarts of the same worker name until
  session reset, and a third worker name is refused. `VisualCropValidator`
  ignores only exact cursor panel window IDs so they are never mistaken for
  DeskAgent's panel.

## Two-cursor catalog comparison (CU-29)

Bench-only comparison runner exercising two isolated `BrowserSearchWorker`
instances against two in-memory loopback catalog shops with independent prices,
shipping rules, revision numbers, and fault switches (`bench/apps/catalog/`).
Packaged profiles under `profiles/` and the single-task path do not change.

```sh
.venv/bin/python -m bench.catalog_compare --mode both
.venv/bin/python -m bench.catalog_compare --mode pair --json /tmp/cu29.json
.venv/bin/python -m bench.catalog_compare --mode pair --headed --search-delay-ms 1500 --cursor-host /path/to/catalog_cursor_host
```

On the isolated Linux host, source `browser-env.sh` before running Chromium.

- **Independent readers and money:** `CatalogReader` (`bench/apps/catalog/reader.py`)
  checks origin, tab ID, query, catalog revision, and that the rendered DOM
  agrees with `/api/catalog` out-of-page, returning typed `CatalogOffer` values
  with cleaned display names (control/bidi/script tags stripped, max 80 chars).
  Money is integer minor units plus currency (no floats). `0` and `"free"` are
  zero; missing, empty, `"TBD"`, `"calculated at checkout"`, floats, booleans,
  and unreadable values are *unknown* (never zero). Different currencies are
  never added or compared.
- **Single deterministic answer:** `compare_offers` builds the answer purely
  from the two quotes with `model_calls: 0`. When a fee is unknown, it prints
  `"at least …"` and names a cheaper shop only if its known total is strictly
  below the other shop's known part. Stale, failed, stopped, unverified, tied,
  currency-mismatch, and non-comparable results name no winner.
- **Mid-search correction:** `BrowserSearchWorker.correct_query(new_query)`
  replaces only that worker's query (dropping prior receipts/evidence and
  ignoring late responses from the old query) within its existing deadline.
  It returns `"accepted"`, `"queued_paused"` (applied on resume),
  `"invalid_query"`, `"stopped"`, or `"finished"`, and never touches the
  sibling worker.
- **Metrics:** Each run reports `makespan_ms` (first worker start to finished
  answer), `real_overlap_ms` (measured overlap between `browser_worker_started`
  and `browser_worker_ended` on one `monotonic_ns` clock; `0.0` in serial
  mode), per-worker duration, `interventions`, `model_calls` (counted at the
  answer step and reported as `0`, with no savings claim), requests per shop,
  `carts`, `checkouts` (must be `0`), and `answer_correct` scored against each
  shop's ground truth. No speed-up is claimed from a single run.
- **Visible runs:** the two windows stand side by side
  (`BrowserSearchSpec.window_frame`), since a covered target gets no cursor.
  `--search-delay-ms` makes both shops answer later so that a person can watch;
  the delay is printed and is part of every time.
- **Mac cursor host:** `tests/fixtures/catalog_cursor_host.swift` reads
  `browser_worker_started`, `browser_target_bounds`, and `browser_worker_ended`
  JSON lines from stdin, feeds the real `BrowserTargetBoundsStore` and
  `WorkerCursorController`, and emits a JSON summary of whether each cursor was
  shown, over which window IDs, and for how long (no titles or text, no
  permissions, ends cleanly when stdin closes, including on a partial line).
