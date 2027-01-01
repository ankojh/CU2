# Ticket 08 — Cua Driver wrapper, window/focus guards and Linux X11 adapter

Ticket 08 adds the shared desktop adapter boundary and a working Linux X11
implementation under `src/deskagent/drivers/desktop/`, the reviewed
`profiles/desktop.json` profile/manifest, and the named desktop acceptance test
file `tests/desktop/test_x11.py` (run via `make desktop-test`).  The macOS native backend is owned by ticket 09; Windows and Wayland are out
of scope.  Ticket 09 documents `MacOSProbe`/`MacOSWatchdog`, the strict
AppKit-host IPC and permissions/Retina/APFS release flow in `docs/macos.md`.
`create_platform_probe()` returns `MacOSProbe` on Darwin.

Importing `deskagent.drivers.desktop` opens no display, spawns no process,
reads no credential and touches no user profile.  The platform probe, watcher
and pinned Cua Driver MCP process are created lazily by explicit constructors
or factories.

## Layout

- `drivers/desktop/platform.py` — shared `PlatformProbe` contract,
  `PlatformCapabilities`, `DisplayLayout`/`DisplayMonitor`, `WindowInfo`,
  `Rect`, `window_ref(pid, window_id)` (`"<pid>:<window_id>"`), explicit
  unavailable placeholders for macOS (ticket 09) and Windows, and
  `create_platform_probe()` / `register_platform_probe()`.
- `drivers/desktop/linux_x11.py` — `LinuxX11Probe` implementing
  `capabilities()`, `front_window()`, `display_layout()`, `watch_input(stop)`
  and `locked()`, plus `list_windows()` and `verify_dispatch_target()`.
  Uses ctypes Xlib, XRandR and XInput2; verifies `_NET_SUPPORTING_WM_CHECK`,
  `_NET_ACTIVE_WINDOW`, `_NET_CLIENT_LIST`, `_NET_WM_PID`, title fingerprint,
  `/proc/<pid>` start ticks + owner, XRandR layout/rotation/scale fingerprint,
  session/accessibility D-Bus health, lock-screen D-Bus services, XTEST device
  identity and an installed EWMH window manager.  Fails closed on Wayland,
  XWayland, headless/missing display, missing WM/session/AT-SPI/XI2, rotated
  layout, lock screen or unidentifiable injected-input devices.
- `drivers/desktop/watcher.py` — XI2 device discovery and `InputWatcher`
  lifecycle around the ticket-03 `LinuxX11Watchdog`/`WatchdogSupervisor` and
  `StopController`.  Exact XTEST pointer/keyboard devices are excluded by
  `(device_id, name, use)` so agent injection is distinguishable; unknown
  source devices, physical Escape, unexpected motion/touch, hotplug and X
  connection loss trip the stop latch.  `watch_input(stop)` accepts a
  `StopController` or `threading.Event`; `watchdog.health()`, `wait_stopped()`,
  `stop_latency_ns`, `revalidate()` and `close()` are available.
- `drivers/desktop/handles.py` — `HandleStore`, `ElementHandle`, `Snapshot`.
  Handles are scoped to `(session_id, pid, window_id, latest snapshot_id,
  revision)`.  A new `get_window_state` invalidates all older tokens/refs.
  Only visible, enabled, actionable controls are issued, capped at
  `MAX_HANDLES = 80`, with password/secret/permission/protected roles/labels/
  flags excluded.  Refs are `n0..n79` per snapshot; semantic actions resolve
  through the pinned `element_token`.
- `drivers/desktop/frames.py` — exact pixel transforms and safe overview
  images.  `WindowMetrics` stores window screenshot `(W,H)` and driver extent
  `(Dw,Dh)` plus scale/rotation/units.  `FrameTransform.map_pixel(x,y)` maps an
  encoded image pixel through optional crop/letterbox/scale exactly as
  `floor((cx + (x + 0.5) * cw / w) * Dw / W)` (likewise y) using rational
  arithmetic.  Rejects bounds errors, letterboxing without complete metadata,
  rotation, unknown driver units, aspect mismatch and scale changes.  Never
  applies DPI twice.  `decode_png`/`encode_png`/`mask_image`/`prepare_overview`
  black out sensitive regions *before* resizing and return `None` when masking
  is uncertain; overviews are capped at 1600×900 or a source crop.
- `drivers/desktop/cua.py` — strict stdio MCP client (`CuaClient`) and high
  level `CuaDriver` (alias `DesktopDriver`) implementing the ticket-01 Driver
  protocol (`observe`, `resolve`, `dispatch`, `read`, `close`), plus
  `DesktopReader`, `DesktopRegistry`, profile/manifest loaders and overview/
  anchor helpers.
- `profiles/desktop.json` — reviewed safety profile (id `desktop`, aliases
  `desktop.records`, mixed desktop profiles) with operations
  `desktop.observe` (read), `desktop.search` (reversible draft),
  `desktop.select` and `desktop.note` (commit/approval), `desktop_reader`
  fields, trusted target definitions (search query `text` control, `Search`
  button, modal `Dismiss` button), empty pixel-region allowlist by default and
  the pinned `cua_driver` manifest/tool schema data.

## Pinned Cua Driver release and MCP schemas

`profiles/desktop.json -> cua_driver` pins the official Linux x86_64 release
`cua-driver-rs-v0.55.0` (version `0.55.0`):

- release asset `cua-driver-rs-0.55.0-linux-x86_64-binary.tar.gz`
  SHA-256 `1cb8aa6d30e5cdf5bf4d222cb3693a50af2c178073a49dc59e88737c5f7807e6`;
- extracted executable `cua-driver` size `37376944`, SHA-256
  `5d7ff450488e6a3e796d5c69c6d835dda71933c15c572097bc3bc6707212f826`;
- MCP transport `stdio`, command argv `["mcp"]`, protocol version
  `2024-11-05`;
- allowlisted tools only: `list_windows`, `get_window_state`, `click`,
  `type_text`, `press_key`, `scroll`, `zoom` (zoom is optional-on-platform but
  present in the tested release);
- normalized input schemas (descriptions removed), parameter names, required
  lists, per-tool SHA-256 and a combined `tools_digest` captured from an actual
  `tools/list` of the pinned binary.

The macOS build of the same release describes five of these tools differently, so
`cua_driver.macos` pins its own definitions, captured from the signed app. Only the
reading tools `list_windows`, `get_window_state` and `zoom` are reviewed there.
`CuaManifest.for_host()` picks the list; on macOS `CuaClient` refuses `click`,
`type_text`, `press_key` and `scroll` before sending anything, and `CuaDriver`
reports them as refused. The prompt bar has its own Swift client and is unaffected.

Download the official release archive outside the repository (do not run
unaudited pipe-to-shell installers and do not modify the system), extract the
executable and point the adapter at it:

```sh
# example local download directory outside the repository (no path is checked in)
mkdir -p "$HOME/.local/share/cua-driver-0.55.0"
curl -fsSL --max-time 180 \
  -o "$HOME/.local/share/cua-driver-0.55.0/cua-driver-rs-0.55.0-linux-x86_64-binary.tar.gz" \
  https://github.com/trycua/cua/releases/download/cua-driver-rs-v0.55.0/cua-driver-rs-0.55.0-linux-x86_64-binary.tar.gz
sha256sum "$HOME/.local/share/cua-driver-0.55.0/cua-driver-rs-0.55.0-linux-x86_64-binary.tar.gz"
tar -xzf "$HOME/.local/share/cua-driver-0.55.0/cua-driver-rs-0.55.0-linux-x86_64-binary.tar.gz" \
  -C "$HOME/.local/share/cua-driver-0.55.0"
export DESKAGENT_CUA_DRIVER="$HOME/.local/share/cua-driver-0.55.0/cua-driver"
```

`CuaClient` verifies the executable size and SHA-256 before every spawn; a
missing/mismatched binary or manifest disables desktop control with
`CuaIntegrityError` / `UNAVAILABLE`.  It never looks up a PATH binary unless
`DESKAGENT_CUA_DRIVER` (or the explicit `executable=` argument) is absent; the
integrity digest is still enforced.  The MCP process is launched in its own
session with a private `HOME`, `XDG_*`, `TMPDIR` and a private telemetry-off
config (`telemetry_enabled: false`), inheriting only an allowlist of
display/session/locale/linker variables and never API keys.  The same MCP
connection/session label is used for state and input.  `initialize` verifies
`serverInfo.name == "cua-driver"` and the pinned version; `tools/list` (with
pagination) is compared against the checked-in normalized schemas and required
tools.  Any difference fails closed (`CuaSchemaMismatch`).  Only the typed
wrappers on `CuaClient` can call tools; raw MCP calls are never exposed to a
planner or model.  Typed arguments are validated against the pinned schema
on every call; `click`, `type_text`, `press_key` and `scroll` use
`delivery_mode: "background"` and exact `pid` + `window_id` only — an
unavailable background route is refused rather than silently escalated to
foreground.  Timeouts/session loss kill the MCP process group and require a
fresh session; mutations are never retried after issue.

## Driver flow, handles and guards

`CuaDriver(probe=..., display=..., executable=..., start_watcher=True,
  controller=..., authority=..., policy_profile=...)` starts the probe,
  input watcher and pinned CUA MCP session lazily.  `scope.windows` must
  contain the canonical `window_ref(pid, window_id)` string of the authorized
  window; the foreground window must be authorized and there must be no modal
  window on its PID.

- `observe(scope, deadline) -> Observation` verifies live capabilities,
  watcher health, lock state, foreground X11/PID/start-time/title/frame
  identity, display layout and CUA `list_windows` agreement, then calls
  `get_window_state(pid, window_id, tree_format="elements",
  include_screenshot=True, max_image_dimension=0)` in the same MCP session.
  It issues a fresh handle snapshot/revision (invalidating old refs/tokens),
  matches the decoded PNG to `screenshot_width/height`, requires
  `coordinate_frame == "window"`, `screenshot_frame_valid == true`,
  `frame_scale == 1` and matching screenshot/driver extents (unknown units
  fail closed), stores `Frame` metadata and returns an `Observation` with
  `Lane.DESKTOP`, masked safe facts and a `frame_id`.  Observations are
  single-window, never full-desktop captures.
- `resolve(step, obs, task) -> Intent` is local and side-effect free.  It
  requires the current observation/snapshot, resolves a node ref through the
  handle store and trusted target definitions in `profiles/desktop.json`,
  requires the operation to be allowed by `task.allow`, computes the real
  effect (fill draft requires a reversible draft operation; Enter/form submit
  requires `form_submit` and is commit; unknown click defaults commit), rejects
  unsupported steps and text entry into non-editable/sensitive controls (and
  rejects CUA-reported `focused: false`), and validates frame pixel bounds for
  `point`.  `point` additionally requires a validated fixture anchor
  (`approve_point_anchor`) and an explicitly authorized `pixel_regions` entry
  in the profile (empty by default) with a known operation/effect and task
  checks; global desktop clicks are never permitted.  `point` resolves the
  image pixel to window-local driver coordinates through `FrameTransform`.
- `policy_surface(observation, scope, intent, task) -> Surface` builds the
  ticket-03 trusted `Surface` (profile, targets, operations, controller,
  authority, live `watchdog_health`, physical desktop lane, slot bindings) for
  `classify`/`begin_approval`/`authorize`.  A missing/unhealthy watcher denies
  classification.  Commit effects require a one-shot permit and host approval;
  draft effects require a reversible registered operation.
- `dispatch(intent, permit) -> Result` consumes the ticket-03 one-shot permit
  through `DispatchGate.handoff_async`, then in a worker thread: rechecks the
  stop epoch, fresh capabilities, lock, foreground/frame/PID/title/display/
  session fingerprint, modal absence and CUA window listing; requires the
  current handle token or rebinds only on a unique stable identity (role,
  label, screenshot bounds) after a fresh read; rechecks all guards and the
  stop epoch immediately before the single mutation call; and never retries an
  issued mutation.  After success it takes one fresh restartable read-back.
  Fill requires positive **fresh** focus evidence for the exact editable
  control before typing: CUA-reported `focused: true` requires a fresh CUA
  state read/rebind, and when CUA omits focus (Linux AT-SPI) the probe runs a
  short-lived local libatspi helper over the private accessibility bus and
  requires exactly one control with role + screen bounds matching the exact
  handle and `FOCUSED + EDITABLE + ENABLED + SHOWING` states.  Missing/
  unavailable evidence, empty evidence, mismatched bounds/role or explicit
  `focused: false` fails closed with zero text entry.  Fill then requires the
  exact authorized text read-back from that control; targeted CUA typing is
  used with no clipboard tool.  Commit actions additionally wait for all
  trusted task checks through `DesktopReader`.
- Mutation result semantics: only an explicit proven refusal
  (`status="refused"` or `effect="refused"` with a refusal code) may return
  `REFUSED`/`effect=NONE`.  Unproven errors, ambiguous/possible effects
  (including a non-proven `effect="possible"`), timeout codes, malformed
  replies/screenshots, JSON-RPC errors, MCP session loss or exceptions after
  sending return `UNKNOWN`/`effect=POSSIBLE` (with the mapped error code),
  invalidate all current handles/frames/observation state, and are never
  retried.  On `stale_element_token`, `ambiguous_window_target` or
  `screenshot_context_missing` proven refusals invalidate handles and perform
  one fresh read, return `REFUSED`/`effect=NONE`, and never replay the
  mutation.  Any read-only observation/read replaces the snapshot and
  invalidates older handles/frames.  A canvas or control without a verifiable
  accessible/checkable outcome cannot be actioned and requires handoff.
- Coordinate `point` dispatch re-reads the exact window with a fresh
  screenshot before clicking and requires: identical window/frame identity
  (PID, window id, bounds, title fingerprint, coordinate frame, scale and
  native 1:1 screenshot/driver extents) and a pixel-identical fresh patch over
  the authorized `pixel_regions` target area containing the mapped point.
  Missing screenshots, changed pixels, geometry/extent changes or any
  unverifiable patch disable the coordinate click and return a refusal with
  zero input; stale handles are invalidated.  A stop latched immediately
  before input (tested deterministically) yields `REFUSED/INTERRUPTED` with
  zero mutation calls.
- `read(check, deadline)` uses `DesktopReader` (`desktop_reader` fields:
  `entry_text`, `visible_record_ids`, `row_count`, `title`, `selected_record`,
  `note`, `modal_open`, `focused_window`, `exists`).  It always takes a fresh
  `get_window_state` read-back (invalidating old handles), checks supported
  subjects `desktop:records`, `desktop:note`, `desktop:window`, and returns a
  `Verdict` with a snapshot-scoped evidence ref; unsupported/uncertain fields
  return `UNKNOWN`, never PASS.
- Vision helpers: `prepare_overview(frame_id=None, max_size=(1600,900),
  sensitive_regions=(), crop=None)` masks regions on the source screenshot
  before resizing and returns a `MaskedOverview` (PNG, RawImage, exact
  `FrameTransform`) or `None` when uncertain; `map_point`, `frame_transform`,
  `raw_image`, `approve_point_anchor` and `zoom_crop(...)` provide the native
  crop/zoom path.  Prefer no image; send at most one overview up to 1600×900
  or a native crop.

## Uncertain effects and journal reconciliation on restart

A desktop mutation that returns `UNKNOWN/POSSIBLE`, times out, loses the MCP
session, receives a malformed/JSON-RPC error reply after sending, or is
interrupted after input was issued is an **unresolved write**.  The driver
invalidates its handles/frames so no later action or stale token can reuse
that observation and never replays the mutation.  When a ticket-04 journal is
in use (serialized by the ticket-11 executor), a receipt left in `ISSUING`
(or moved to `UNCERTAIN`/`BLOCKED`) must be reconciled on restart by an
independent local read-back — fresh `observe`/`DesktopReader` checks against
the persisted application state, or operator review — before any new mutation
is dispatched.  Reconciliation transitions the receipt from `ISSUING` to
`VERIFIED` (outcome proven by trusted read-back), `FAILED` (outcome provably
absent) or `UNCERTAIN`/`BLOCKED` (requires operator review); it never
re-sends input.  If the outcome cannot be proven, the receipt stays unresolved
and the action stays blocked for handoff.  This is why only explicit proven
refusals return `effect=NONE`.

Known limits (fail closed): Wayland/XWayland and headless desktops are
rejected; rotation and unknown driver units/scales are rejected; Windows and
macOS return explicit `UNAVAILABLE` until their own fixture suites pass
(ticket 09 supplies macOS); coordinates on Windows/other OS are never used;
lock screen must be verifiably inactive; elevated desktops and unattended
physical-device access are out of scope; a canvas without verifiable outcome
requires handoff; hardware input latency is not measured on synthetic Xvfb;
`DesktopReader` cannot read the GTK fixture's private note (it returns
`UNKNOWN`), and the GTK fixture exposes no accessible select/note controls, so
the reviewed profile registers those operations for future executor work.
Killing the X server under the existing ticket-03 `LinuxX11Watchdog` triggers
Xlib's fatal process I/O termination (fail-closed by process death) rather
than an observable in-process latch; synthetic IPC/hotplug/unknown-origin
faults cover in-process stop paths.  Thread/process kill and Xlib I/O failure
are not silently recovered: restart requires fresh capabilities, a fresh MCP
session and journal reconciliation as above.

## Isolated Linux X11 test environment

Run desktop tests from the repository root after sourcing the external local
overlay (no overlay paths are checked into the repo):

```sh
source ../.build-tools/x11-env
export DESKAGENT_CUA_DRIVER=/path/outside/repo/to/pinned/cua-driver
make desktop-test
make check
make wheel-smoke
```

`../.build-tools/x11-env` puts the isolated `Xvfb`, `gtkpython`
(`DESKAGENT_GTK_PYTHON`), `Openbox`, `at-spi2-registryd`, `gdbus`, `xprop`,
`libXi.so.6` and `libXtst.so.6` on `PATH`/`LD_LIBRARY_PATH`.  Tests must start
their own disposable Xvfb display, private session D-Bus daemon, private
accessibility D-Bus daemon (with `AT_SPI_BUS_ADDRESS`, running
`at-spi2-registryd --use-gnome-session`), Openbox window manager and the
`bench/apps/desktop/gtk_app.py` fixture, set `DISPLAY`/`DBUS_SESSION_BUS_ADDRESS`
/`AT_SPI_BUS_ADDRESS` for the test/probe/CUA child, and tear down every process
group and temporary directory.  Never point tests at the operator's real
display, session bus, accessibility bus or desktop.  If using
`at-spi-bus-launcher` instead of an explicit accessibility bus, its D-Bus
service files contain absolute `/usr/libexec/...` paths; copy them into a
temporary XDG data directory with adjusted absolute paths — do not edit system
files or check local paths into the repository.  Tests use the GTK fixture's
private state/ledger files (and isolated loopback only when marked
`allow_loopback`); `tests/conftest.py` blocks all other network access.

The pinned CUA binary must be present for live acceptance tests; the tests
report a missing binary/display as blocked/skipped (never as a pass) and the
handoff records the blocker explicitly.  `make check` remains offline and does
not require a display or CUA binary; `make desktop-test` is the named desktop
suite; `make wheel-smoke` verifies `profiles/desktop.json` and the pinned
manifest load from an installed wheel outside the checkout.

## Verification notes and handoff evidence

Commands run on this Linux x86_64 Debian development host, with only
disposable Xvfb + private D-Bus + private AT-SPI/registryd + Openbox + GTK
fixture and the pinned CUA Driver 0.55.0 binary downloaded outside the repo
(`DESKAGENT_CUA_DRIVER` set for the named desktop run):

- `make desktop-test` (with `source ../.build-tools/x11-env && export
  DESKAGENT_CUA_DRIVER=$(realpath ../.build-tools/bin/cua-driver)`) —
  **44 passed, 0 failed, 0 skipped** (81.89 s; two intentional metric
  warnings). Real GTK fixture observation, semantic click and draft fill with
  fresh read-back and positive fresh OS/AT-SPI focus evidence, ticket-03
  classify/authorize/permit flow, stale/foreground/modal/lock/scale/session
  refusals, duplicate windows, fake-MCP error replays, exact frame property
  tests (1×, 1.25×, 1.5×, 2×, negative origins, nonzero crops/letterbox),
  masking before resize, watcher and overview/zoom checks all executed.
  Follow-up deterministic tests also cover missing/unavailable/wrong focus
  evidence with zero `type_text`, explicit proven refusal vs. unproven /
  timeout / malformed / JSON-RPC / possible result shapes (including a
  fill timeout after send), fresh point-patch mismatch/frame-identity/
  missing-screenshot refusals with zero click, and a stop latched immediately
  before input (`REFUSED/INTERRUPTED`, zero mutation calls). Without
  `DESKAGENT_CUA_DRIVER`, the real-driver subset reports an explicit
  `BLOCKED` skip reason and is never counted as a pass.
- Measured synthetic Xvfb/XTest timings (literally printed by the named test
  warnings, **not physical hardware**):
  - watcher stop latency (100 warm XTest motion samples): p50 = 0.23 ms,
    p95 = 0.26 ms, max = 1.14 ms (internal input-to-fence measurement).
  - `CuaDriver.observe` (100 warm observations against the real GTK fixture,
    including capabilities/identity checks and fresh `get_window_state`
    snapshot/screenshot): p50 = 289.94 ms, p95 = 365.35 ms,
    max = 396.67 ms.
- `make check` — locked sync, Ruff lint/format, strict mypy (78 files), schema
  check and offline tests: **735 passed, 174 deselected** (the 44 desktop
  tests are excluded from `make check` by the `desktop` marker).
- `make wheel-smoke` — **passed**; the installed wheel outside the checkout
  bundles and loads `deskagent/_resources/profiles/desktop.json` with pinned
  CUA version `0.55.0`, release tag/asset/executable digests, seven allowed
  tools, checked-in normalized schemas and reader/target definitions, with no
  network, display or API-key access.
- Test-written/ review findings resolved in the adapter: D-Bus addresses ending
  in `,guid=...` now parse for reachability; `locked()` now fails closed
  (`True`) when the local X display is missing or cannot be opened, in addition
  to missing/unreachable lock services; fill requires positive fresh exact
  control focus evidence (CUA fresh read or OS/AT-SPI); only explicit proven
  refusals return `NONE` after issue; coordinate point input requires a fresh
  frame identity and pixel-identical target patch; and a final stop check runs
  immediately before submitting input.
- Remaining limitations/fixture observations (not silent passes):
  - Synthetic Xvfb/XTest timings are not physical hardware latency; hardware
    input latency is NOT MEASURED/BLOCKED on this host.
  - macOS AppKit backend and permissions/Retina checks are BLOCKED pending
    ticket 09; Windows/Wayland are out of scope and return `UNAVAILABLE`.
  - Killing Xvfb under the existing ticket-03 `LinuxX11Watchdog` causes Xlib's
    fatal I/O termination of the process rather than an observable in-process
    latch; synthetic IPC/hotplug/unknown-origin faults cover the in-process
    fail-closed paths.
  - The shared fixture harness (`bench/fixtures.py`) calls `init_ledger` for
    its private ledger (around line 584); standalone GTK test helpers start
    the fixture without that harness, so `tests/desktop/test_x11.py` creates
    the disposable `events` table itself before launching GTK. Direct AT-SPI
    widget changes are persisted by the fixture's next control `observe`
    call.
  - `load_desktop_profile` validates manifest structure/digests; an altered
    valid-hex executable digest in a copied profile is caught by the mandatory
    `CuaClient` executable digest/size check before any Popen/spawn.
