# Ticket 09 — Native macOS AppKit host, permissions, Retina and release

Apple silicon macOS 14+ is a first-class v1 release target alongside Linux
X11.  The macOS backend consists of:

- `mac/DeskAgent.xcodeproj` — two native targets in Swift 5 language mode
  (`SWIFT_VERSION=5.0`): the `DeskAgent` menu-bar host (`local.deskagent.host`,
  LSUIElement) and the AppKit `Fixture` (`local.deskagent.fixture`,
  product `DeskAgentFixture.app`).
- `mac/DeskAgent/{App,Bridge,Permissions,WindowProbe,InputWatch,Approval,KeyStore}.swift`
  — the trusted AppKit entry point, strict worker IPC, permissions/Cua release
  identity checks, AX/CG window/display probe, listen-only CGEvent tap,
  native approval sheet and Keychain store.
- `mac/Fixture/FixtureApp.swift` — AppKit fixture (`local.deskagent.fixture`,
  `DeskAgentFixture.app`) implementing the ticket-02 `--config` contract,
  ready metadata, persisted state JSON, SQLite ledger, loopback control API,
  duplicate windows, searchable records, secure field, delayed sheet, focustheft/scale/cancel/modal/inaccessible-canvas faults and custom canvas.
- `src/deskagent/drivers/desktop/macos.py` — worker-side host bridge,
  `MacOSProbe`, `MacOSWatchdog`, Cua pin/lifecycle helpers, credential
  descriptor reader, trusted approval validator and APFS workspace hardening.
- `packaging/macos/` — app assembly, Developer ID signing, notarization,
  DMG, checksum, verification, install/uninstall and license files.
- `tests/desktop/test_macos.py` — Linux-executable contract/simulated fault
  tests plus gated real Mac tests; run with `make mac-test`.

Importing the Python modules opens no display, spawns no process, reads no
credential or Keychain item and touches no user profile.

## Host/worker IPC and lifecycle

The Swift host launches the bundled arm64 Python 3.12 worker with
`Process` and anonymous pipes only (no shell, no sockets, no inherited parent
environment/API keys).  Worker stderr is not a logging channel; status goes
through structured messages.  The worker environment is a minimal allowlist:
`HOME`, `TMPDIR`, locale, `PYTHONPATH` (bundled site-packages),
`PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1` and the descriptor numbers:

| Environment variable | Inherited anonymous pipe |
| --- | --- |
| `DESKAGENT_HOST_IN_FD` / `DESKAGENT_HOST_OUT_FD` | NDJSON host→worker / worker→host (defaults 0/1) |
| `DESKAGENT_CONTROL_FD` | private stdio pipe (fd 2, read end assigned to `Process.standardError`) carrying length-prefixed frames `{type:1 byte N/C/S, length:u32be, payload}`: nonce (32 bytes), Keychain credential JSON, priority stop reason |
| legacy test-only `DESKAGENT_NONCE_FD` / `DESKAGENT_CREDENTIAL_FD` / `DESKAGENT_STOP_FD` | explicit descriptor overrides for direct `MacHostBridge` contract tests only (not used by the Process host) |

The host uses only Foundation `Process` stdio `Pipe` objects; it does not rely
on extra-fd inheritance across `Process`.  The worker duplicates fd 2 aside and
redirects Python stderr to `/dev/null` so control framing is never polluted.
A nonce frame is sent once; credentials are sent as a private `C` frame only
on request; priority stop is an `S` frame written and fenced synchronously
before any UI update.  All pipe writes run with `SIGPIPE` ignored and handle
EPIPE/broken pipes fail-closed.  Release builds ignore and refuse
`DESKAGENT_SELFTEST_*` path overrides; those overrides are compiled only under
`#if DEBUG`.

Every line is strict UTF-8 NDJSON, at most **64 KiB** including the newline,
with exactly `{v:1,id,kind,epoch,body}`.  Only `hello`, `task`, `heartbeat`,
`front_window`, `event`, `approve`, `cancel`, `stopped`, `status` and
`shutdown` are accepted.  IDs are unique opaque identifiers (duplicate or
replayed IDs, late responses, unknown kinds, wrong versions, non-monotonic
epochs, malformed JSON/UTF-8 and oversized lines fail closed).  A timeout or
protocol violation marks the bridge dead, rejects pending requests and
invokes disconnect callbacks; the watchdog trips stop on disconnect.

The nonce handshake is mandatory: the host writes the 32 random-byte nonce
frame to the private control pipe; the worker replies `hello` with
`{protocol:1, role:"worker", nonce_sha256, pid, version}`; the host verifies
the digest and replies `hello` with `{ok:true, role:"host",
bundle_id:"local.deskagent.host", nonce_sha256, protocol:1}`.  Any other
message before handshake fails closed; the reader synchronizes on the
authenticated hello validation and start completion before processing any
subsequent message, and worker handlers are registered before the handshake
so coalesced hello+task pipe reads cannot drop callbacks or emit spurious
ACKs (task without a registered handler fails closed instead of ACKing).  `MacHostBridge` and `StrictBridge`
implement both ends (real pipe tests cover success, short nonce, wrong nonce,
malformed hello, oversized line, duplicate ID, timeout and disconnect).

Heartbeats run every **250 ms**; two missed beats (500 ms) revoke and trip
`watchdog_timeout` through the existing ticket-03 supervisor.  Stop is
latched immediately on either process exiting.  On Escape, unknown input,
permission loss or display/session events the host first fences dispatch and
writes the priority stop pipe (`DESKAGENT_STOP_FD`), then updates UI.

## Permissions and trusted surfaces

The host presents a menu-bar menu showing the current foreground app, active
operation and an always-enabled **Stop** item.  Start, Review and trusted
approval are native AppKit only; no web-based approval surface exists.

Normal runs never prompt:

- DeskAgent checks its own Accessibility trust with
  `AXIsProcessTrustedWithOptions(prompt:false)`.
- Screen Recording and listen-event access are checked with
  `CGPreflightScreenCaptureAccess` and `CGPreflightListenEventAccess`.
- Input Monitoring (`CGRequestListenEventAccess`) and screen recording
  requests are issued only from explicit operator setup, never from normal
  capability probes.
- `cua-driver doctor` and `cua-driver permissions grant` run only during
  explicit setup, with the pinned verified CLI.  The UI explains that the
  user must enable Accessibility and Screen & System Audio Recording for
  CuaDriver themselves in System Settings.  Never edit TCC or infer one
  process's grants from another.
- After permission changes the operator fully quits/relaunches the app and
  uses **Verify Setup After Relaunch**, which rechecks capabilities and a
  real non-protected window read.  Permission loss during a run trips stop;
  resuming requires a fresh operator command, fresh observation and epoch.

If desktop permissions are denied, the managed Chromium/browser and
workspace/tool lanes remain available with explicit lane status
(`MacOSProbe.lane_availability()`), while the desktop lane reports exact
missing checks and remediation.

## Focus, coordinates, Retina and stop

`WindowProbe.swift` combines `NSWorkspace.frontmostApplication` with AX
focused/role/subrole/modal/bounds/PID/launch time/bundle ID, `CGWindowList`
window identity/number, and `CuaDriver` window identity.  Matching is unique:
never by title alone; duplicate or ambiguous matches fail closed.  System
authorization prompts (`SecurityAgent`, `AuthorizationHost`), `loginwindow`,
Keychain Access, secure text fields/subroles and the host itself are excluded
without reading secure values.  Before dispatch the Python probe rechecks
frontmost window identity, non-modal status (including other modal windows of
the same PID), PID launch identity, console session identity, display layout
and lock state; never force-focus another window.

Display geometry uses Quartz top-left global coordinates (`CGDisplayBounds`,
`CGDisplayRotation`, NSScreen backing scale factor) and `macos_points` units.
`appkit_to_quartz`/`quartz_to_appkit` convert at the AppKit boundary only.
`validate_snapshot_geometry` keeps screenshot pixels, CUA window-local driver
coordinates and window points distinct: Retina 2× screenshots may be
`W×H = 2 × driver extent`, with `frame_scale` matching the verified display
scale; unknown/inexact/mixed-scale or spanning windows, rotated displays and
inconsistent screenshot metadata are rejected.  Known fixture anchors must be
verified and synthetic injection must be separable (`point_input_allowed`)
before coordinate clicks are enabled; otherwise only semantic AX actions are
allowed.  Tests cover 2× Retina, 1× external left/above primary, scaled
modes, resize/title-bar origin offsets, moving between monitors, point patch
verification and screen/session/display changes tripping stop.

The listen-only CGEvent tap runs on a dedicated run loop and never suppresses
real input (`.listenOnly`, returns the event unchanged).  It tracks tap
disable/timeout, permission loss and disconnect, and stops on Escape, physical
typing/clicks, pointer motion/takeover and unknown-origin events.  A known
agent event is disregarded only with verified origin AND exactly one matching
pending operation; unknown sources stop even if timing matches.  Ordinary
typing stop is suspended only while trusted local approval mode is active and
all actuation is fenced; Escape always stops.  If Cua injection cannot be
reliably attributed, coordinate clicks are restricted to semantic actions.

## CuaDriver.app identity, arm64 CLI pin and lifecycle

`profiles/desktop.json -> cua_driver.macos` pins the official release
`cua-driver-rs-v0.55.0` arm64 macOS asset.  Values were verified against the
GitHub release manifest and the downloaded asset on 2026-12-21:

- asset `cua-driver-rs-0.55.0-darwin-arm64.tar.gz`, size `70055788`,
  SHA-256 `2749dfbc95d5735fd848926725bb8dae137a3526c239e1ef2cd7ae0767956878`;
- installed app `/Applications/CuaDriver.app`, bundle ID `com.trycua.driver`,
  version `0.55.0`, executable `cua-driver`;
- app executable size `53103856`, SHA-256
  `cfcbf081f6aece19c723eb9b83b20ef94fcbf477ba5df33a9b35ff9f7fb6e250`;
- standalone CLI `cua-driver` size `53103536`, SHA-256
  `eebc22cb1251d9546ee6417eaa74dcf77899810c9dfe8f6dac60617bfa0ca451`;
- signing identifier `com.trycua.driver`, Team ID `YCK386LBJ7` (present in the
  official embedded provisioning profile and app binary) and Developer ID
  Application authority verified at runtime by `codesign` and `spctl`.

`verify_cua_installation` (Python) and `Permissions.verifyCuaInstallation`
(Swift) check app path/Info.plist/executable and CLI digests/sizes, signature
validity, signing identifier, team ID, Developer ID authority and Gatekeeper
assessment before starting `cua-driver mcp`.  Missing/mismatched pins fail
closed with `CuaVerificationError`/unavailable capabilities.  The installed
signed app is used; it is not silently replaced or downloaded.  `CuaClient`
resolves the verified CLI on Darwin and the manifest keeps the same seven
allowlisted MCP tools and no raw MCP calls.

`cua-driver mcp` proxies to the installed macOS app; killing the proxy is not
assumed to kill the Cua daemon.  Synthetic agent input is attributed only to
live processes whose code signature (`SecCodeCopyGuestWithAttributes` /
`SecCodeCheckValidity`), signing identifier, team ID and verified executable
path match the installed CuaDriver.app; bundle ID/path alone is never trusted.
Events also require exactly one matching pending operation, otherwise they
stop.  Host WindowProbe matches a focused AX window to exactly one CG window
by PID, title and bounds; duplicate same-title/same-bounds windows are
rejected instead of picked by index/order.  `CuaDaemonGuard`/`CuaSessionGuard` close and
invalidate handles/frames at stop, list unreconciled in-flight writes for
reconciliation, require a fresh session token and trip stop when the Cua app
relaunches while the worker is alive.  No driver-side queued sequences are
used.

## Keychain and Application Support

Provider credentials live in macOS Keychain (`kSecClassGenericPassword`,
service `local.deskagent.host`, accessible when unlocked this device only).
`KeyStore.releaseCredential` writes `{key_id, value}` JSON as a private
control-pipe `C` frame; secrets never enter argv, environment, logs, Cua,
browser or child tools.  `MacHostBridge`/`read_credential_descriptor`
validates the private descriptor (bounded size, strict JSON fields) in the
worker.  Local data is under `~/Library/Application Support/DeskAgent` with
owner-only `0700`; the host and Python reject symlinks, wrong ownership or
group/world permissions.

## APFS workspace hardening

`probe_volume_contract` / `WorkspaceCapabilities` inspect the selected volume
for APFS identity, case/Unicode behavior, Finder alias detection, an actual
create-only hard-link probe (second link to same destination must fail EEXIST
without replacement) and directory fsync capability.  If any guarantee is
missing, drafts are disabled on that volume
(`APFSContract.drafts_enabled=False`, `DraftDisabledError`).  `HardenedWorkspace`
and `APFSWorkspaceGuard` inspect existing directories for case-folded and
NFC/NFD Unicode collisions, refuse Finder aliases/symlinks without resolving
them, and check the destination parent before delegating to the ticket-07
POSIX workspace implementation.  The actual Mac tool lane constructs its
workspace through `workspace.open_workspace()` (used by `Toolkit`), which on
Darwin reads volume metadata with `darwin_volume_metadata()` and always wraps
`Workspace` in `HardenedWorkspace`; reads/probes/finds/drafts all pass through
the guard.  Ticket 11's executor uses the same factory; the workspace/tool lane
remains available even when drafts are disabled on a volume.

## Packaging, signing, notarization, DMG and lifecycle

All scripts fail safely (`exit 2`, `BLOCKED: …`) when a required macOS tool,
arm64 Python 3.12 distribution, pinned browser assets, signing identity,
notarization credentials or signed/notarized app is absent:

1. `packaging/macos/build_app.sh` (`make mac-package`) — requires Darwin arm64
   macOS 14+, `xcodebuild`, `uv`, `lipo`,
   `DESKAGENT_MACOS_PYTHON_ROOT` (arm64 Python 3.12 `bin/python3.12` + stdlib)
   and `DESKAGENT_PLAYWRIGHT_BROWSERS` (pinned browser assets).  Builds the
   Xcode target, bundles the arm64 Python runtime, locked wheel core,
   `worker_entry.py`, browser assets and Cua Driver/third-party licenses; verifies
   every bundled executable is arm64 and Info.plist is valid.
2. `packaging/macos/sign_app.sh` (`make mac-sign`) — requires
   `DESKAGENT_SIGN_IDENTITY` (Developer ID Application in keychain); signs
   nested executables/dylibs/frameworks deepest-first then the app with
   hardened runtime, timestamp and `DeskAgent.entitlements`, then verifies with
   `codesign --verify --deep --strict`.
   The build script inspects every executable/dylib: Mach-O files must include
   arm64 via `lipo`, shebang scripts (pip/Playwright shims) are handled
   separately and rewritten to bundled python3, Playwright package must match
   lock version 1.66.1 / Chromium 1260, and the host sets
   `PLAYWRIGHT_BROWSERS_PATH` to `Contents/Resources/browser`.
3. `packaging/macos/build_dmg.sh` (`make mac-dmg`) — requires a signed,
   notarized/stapled app; creates an APFS UDZO arm64 DMG with Applications
   symlink and licenses and writes `DeskAgent-0.1.0-arm64.dmg.sha256`.
4. `packaging/macos/notarize.sh` (`make mac-notarize`) — requires
   `DESKAGENT_NOTARY_KEYCHAIN_PROFILE` (preferred) or Apple ID/team/app
   password env; submits with `xcrun notarytool --wait`, requires `Accepted`,
   staples and verifies with `stapler`, `codesign` and `spctl`.
5. `packaging/macos/verify_release.sh` — checks DMG checksum, arm64, plist,
   signatures, stapling and Gatekeeper assessment.
6. `packaging/macos/install.sh` / `uninstall.sh` — install a verified
   notarized app into `/Applications`; uninstall removes the app and
   optionally `--purge-data` for Application Support.  Permission revocation is
   always a manual System Settings action; Keychain credential deletion is
   documented and never silently edits TCC.
7. `packaging/macos/INSTALL.txt` and `README.md` — install, update, uninstall,
   permission revocation and local-data removal instructions.

Signing credentials stay outside source control.  The repo contains only
Cua Driver license/notice files from the official asset
(`packaging/macos/licenses/`); browser assets/licenses are staged at build time
from the pinned environment.

## Explicit setup, restricted lanes and stop wiring

`startSession` never aborts all lanes when listen-only input monitoring is
denied: it records `desktopLaneBlockedReason`, starts the worker in restricted
mode and reports desktop blocked while browser/workspace/tool lanes stay
available with explicit status.  The Swift host's setup verification shows
the host AX/CG `WindowProbe` foreground read and the Cua `get_window_state`
verification separately; the Python `MacSetupSession.verify_after_relaunch`
requires a real `window_read` and cannot pass based on an AX read alone.
`worker_entry.py` reads the priority stop pipe, stops on cancel/shutdown or
two missed 250 ms host heartbeats (exiting the stale worker), handles
`verify_cua_window_state` using real `CuaClient.get_window_state`, and the
host terminates the worker if handshake/request timeouts or stop leave it
running.  `DeskAgent.app --bridge-selftest` exercises the real Process launch
with private nonce/credential/stop descriptors plus a closed-descriptor
negative path; macOS CI runs it.

## Live acceptance runner

`packaging/macos/live_acceptance.py` is the opt-in live runner used by the
gated tests in `tests/desktop/test_macos.py` (no unconditional skip):

```sh
DESKAGENT_MAC_LIVE=1 \
DESKAGENT_MAC_DESKAGENT_APP=/path/to/DeskAgent.app \
DESKAGENT_MAC_FIXTURE_APP=/path/to/DeskAgentFixture.app \
uv run --no-sync python packaging/macos/live_acceptance.py
```

Steps: `bridge` (bundled host/worker Process nonce handshake, task ack,
positive priority stop ack + clean worker exit status 0, closed-control-pipe
expected worker exit status 2 with host SIGPIPE guard), `cua-fixture`
(real signed Cua `get_window_state` + semantic click mutation verified in
state and ledger), `retina` (2× Retina snapshot metadata, exact pixel/point
mapping and coordinate click on the known record target; reports BLOCKED when
no 2× display is attached), `focus` (unique foreground match and rejection of
duplicate same-title/same-bounds windows).  Prerequisites: Apple silicon
macOS 14+, logged-in sandbox account, built host/fixture apps, signed
/Applications/CuaDriver.app, actual Accessibility/Screen Recording/listen
permissions, and `DESKAGENT_MAC_LIVE=1`.  Exit codes: 0 passed, 2 BLOCKED
prerequisite, 1 failed verification.  Missing hardware, signing access,
permissions or bundled Python/browser assets are reported as BLOCKED, never
as passes.

## Integration points for tickets 11 and 12

- Ticket 11 executor: construct `CuaDriver(probe=create_platform_probe())` on
  macOS (which returns `MacOSProbe`), inject the Cua driver through the shared
  Driver protocol, use `HardenedWorkspace` for workspace drafts, honor
  `point_input_allowed()`, and use `CuaSessionGuard`/`CuaDaemonGuard` at stop.
  No platform imports belong in core executor logic.
- Ticket 12 operator: `MacHostBridge.from_inherited()` is the worker-side
  contract of `App.swift`/`Bridge.swift`; `MacApprovalRequester` validates the
  native `approve` sheet response; `KeyStore` releases credentials through the
  private descriptor; `MacSetupSession`/`run_cua_setup` drive explicit setup;
  `status` actions and message kinds are the stable handshake between the
  Swift host and the later Python operator CLI.  `worker_entry.py` is the
  bundled bootstrap placeholder extended by ticket 12's operator runtime.

## Tests and truthful status

Run:

```sh
make check          # offline lint, strict mypy, schema check, unit/integration tests
make mac-test       # ticket 09 tests; real Mac checks skip explicitly as BLOCKED on Linux
make wheel-smoke    # installed wheel verifies bundled desktop profile/pin
source ../.build-tools/x11-env
export DESKAGENT_CUA_DRIVER=$(realpath ../.build-tools/bin/cua-driver)
make desktop-test   # Linux X11 regression in isolated sessions only
```

`make mac-test` on this Debian x86_64 host executes the Linux-executable
contract and simulated bridge-fault tests; real Mac hardware, signed app/
fixture launches, actual Accessibility/Screen Recording/Input Monitoring
permissions and live Cua/window/Retina checks are **BLOCKED** and skipped
explicitly, never counted as passes.  The live tests call
`packaging/macos/live_acceptance.py`; they run when its concrete prerequisites
are present on a provisioned Mac and skip only with the specific BLOCKED
prerequisite on other hosts.  Signing/notarization/DMG checks and
macOS CI `xcodebuild` results are also BLOCKED until run on an Apple silicon
Mac with the required signing/notarization access.  Actual command results
and counts from the current host are recorded in the ticket handoff.

## Ticket 12 operator integration (signed host and bundled CLI)

Ticket 12 connects the ticket 09 AppKit host and the bundled worker to the
trusted operator controls:

- `mac/DeskAgent/SessionController.swift` is compiled into the `DeskAgent`
  target (see `mac/DeskAgent.xcodeproj/project.pbxproj`) and integrated with
  the existing menu bar. It adds **Run Task…**, **Store Provider Credential…**
  and **Delete Provider Credential…** while preserving Start Secure Session,
  Stop, Review and the existing setup items. Trusted intent is collected only
  in a native AppKit dialog (hidden secure fields for goal and slot values;
  no web, file, argv, environment or piped-stdin surface). Clicking **Send
  Trusted Intent** first shows a second context-specific egress preview dialog
  (account, scope, allowed operations, expected verified outcome, local-only
  vs named-cloud Anthropic Haiku 5.5 egress, and slot field/content categories
  with values hidden); only a deliberate click on **Confirm & Send Trusted
  Intent** dispatches, exclusively as a bounded `I` frame on the private fd2
  control pipe. Stop/cancel closes a pending preview and clears it.
- `Bridge.swift` keeps the 09 nonce (`N`), Keychain credential (`C`) and
  priority stop (`S`) frames and adds `sendTrustedIntent` for the `I` frame
  (maximum 8192 bytes, refused while fenced or stopped). Approval prompts
  continue through the native AppKit `ApprovalController` sheet; the canonical
  approval-display digest aligns integral floats (`1.0`, `0.0`, `-0.0`) and
  integers across Python and Swift via a shared vector; the worker's
  `approval_cancel` event invalidates that sheet immediately when a run is
  stopped/cancelled, and late replies are discarded by the controller and
  `PermitAuthority` rechecks.
- Stop is fenced before UI or acknowledgement: `AppDelegate.signalStopImmediately`
  writes the priority stop frame and marks the session controller as stop
  latched synchronously before dispatching UI updates; the worker trips its
  shared `StopController` on reading `S` before acknowledging and lets any
  active run return a cancelled/uncertain outcome. Stale `run_complete` events
  are ignored once stop is latched.
- `packaging/macos/worker_entry.py` keeps the idle handshake/selftest task path
  and `verify_cua_window_state`; it adds trusted-intent execution from `I`
  frames and `HostBridgeKeychain`, which reads provider credentials only from
  the private `C` frame after explicitly requesting them from the host
  KeyStore. Approvals in worker mode use `MacApprovalRequester`-equivalent
  bridge calls only; there is no TTY fallback on macOS.
- Stable private account paths are resolved from `pwd.getpwuid` (never the
  per-launch `HOME` directory supplied by the host): journal, knowledge,
  scopes, run reports and the session lease live under
  `~/Library/Application Support/DeskAgent` with owner-only 0700/0600
  permissions, so scope IDs and recovery state survive worker restarts even
  though the host launches each worker with a fresh temporary `HOME`.
- On macOS the CLI permits only `status` and `stop` for an active run. All
  other commands (`doctor`, `run`, `skill run`, `review`, `purge`) are refused
  before prompts, path resolution, purge or diagnostics with
  `macos_cli_restricted` (exit 3) and a remediation to use the signed host's
  **Run Task…** menu / review window. The worker still exposes the same
  owner-only local control socket for active-run stop/status from another
  terminal, peer-UID checked and limited to stop/minimal status.
- `examples/{orders,workspace}.json` show the named operator profile shapes;
  the runtime selects only the allowlisted profile names and never accepts a
  file as a privileged profile. `docs/linux.md` and `docs/privacy.md` cover
  the Linux operator workflow, deletion/rotation and restricted-app guidance.

macOS execution of the new Swift session controller, native dialogs,
Keychain round-trip, real Chromium and Toolkit lanes and physical
Accessibility/Screen Recording permissions is BLOCKED/NOT RUN on this Linux
host; those checks are explicitly gated and never counted as passes. Static
Swift/Xcode-project/internal-frame contracts and the Python/worker side are
verified on Linux where executable.

## Ticket 14 native learning controls and worker flow

`App.swift` adds native menu items **Capture Learning Session…** and **Review
Learning Procedures…** (enabled only for a live handshaken, non-stopped
session). `SessionController.swift` presents native AppKit dialogs with hidden
secure goal/body/query fields, validates allowlisted profile/account/loopback
origin/workspace paths, and sends a bounded trusted JSON intent only over
`Bridge.sendTrustedIntent` on the private fd2 `I` frame:
`{v:1, purpose:"learn", command:"capture"|"candidates"|"test"|"approve"|
"disable"|"rollback"|"reconcile"|"withdraw", ...}`. The worker detects learning
intents before `parse_worker_intent`, validates them strictly with
`parse_learning_intent`, publishes a `WorkerMacLearningOperator` through the
same stop-fencing coordinator, routes capture/approval/rollback exclusively
through the signed host's native `ApprovalController` sheet (nonce/prompt/
display digest/epoch/expiry/approved exact bool validation, no TTY fallback),
and emits `learn_output` / `learn_result` events that the host records for the
Review window. The macOS CLI itself still permits only `status` and `stop`.
Worker/fake-host parity and Python-side contracts execute on Linux; native
Swift compilation, physical AppKit approval sheet, Xcode/notarization and live
Mac capture/replay remain **BLOCKED/NOT RUN** on this host.

## Claude Code integration

Open DeskAgent.app, then run `bash packaging/macos/install_claude_mcp.sh` once.
The default is `~/Applications/DeskAgent.app`. Pass the absolute app path
as the first argument for another location. The script checks the signature
and registers a user-scoped stdio server for all projects. Open a fresh
Claude Code session and check `/mcp` or run `claude mcp get deskagent`.

Try “Use DeskAgent to validate hello.txt containing Hello, then request
review.” The draft and orders_search tools validate only by default.
Set review=true to open a native review. From idle, **Start Secure Session
& Send** launches the worker with the reviewed request. Cancel discards it.
A stopped session requires a fresh start. Check **DA** for the result.
The status tool reports session readiness. The last_result tool reports
a session-wide outcome, which may belong to a different task. Neither
validation nor an open review proves execution.

Drafts accept simple .txt or .md filenames under ~/DeskAgentWorkspace/drafts
and up to 4096 UTF-8 bytes. Orders searches require the port of a running
local orders fixture and a query of up to 512 UTF-8 bytes. No file contents,
order records, or screen data are returned. Claude Code handles its own
authentication and may send your prompt and tool arguments to its provider.
Keep secrets out of proposals. DeskAgent uses the reviewed local skills,
so the native natural-language planner's API key is unnecessary here.

Any local client with access to the private endpoint can propose a task.
The app treats proposals as untrusted, validates them again, and requires
a local click. Check the full proposal including the destination before
approving. There is no MCP approval, shell, credential or generic input tool.
Remove the registration with `claude mcp remove deskagent -s user`.
