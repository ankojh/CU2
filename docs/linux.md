# Linux operator guide (Debian x86_64, X11)

Ticket 12 adds the trusted operator CLI on top of the ticket 11 runtime. The
default Linux release target is Debian x86_64 with a foreground TTY and X11
when the desktop lane is used; managed Chromium and the scoped workspace lane
also work in headless/CI sessions with a foreground PTY for approvals.

## Build, test and package

```sh
# locked sync, Ruff, strict mypy, schema check and offline tests (includes
# offline operator tests; browser/desktop/live markers excluded)
make check
make operator-test        # full operator suite, including real Chromium when provisioned
make controller-test      # ticket 11 regression suite
make wheel-smoke          # installed wheel outside the checkout
make linux-package        # dist/linux: wheel, hash-locked requirements, provisioning/install scripts
```

`make linux-package` stays offline by default. It builds in a fresh private
staging directory and publishes only the named package outputs into
`dist/linux` (or the absolute `DESKAGENT_LINUX_PACKAGE_DIR` you supply):
`deskagent-0.1.0-py3-none-any.whl` with locked build constraints,
`requirements.txt` with `--hash=sha256:` entries from `uv.lock`,
`provision_chromium.sh`, `install.sh`, `manifest.json` and `SHA256SUMS`.
Unrelated files in an existing destination are preserved; relative, root,
non-directory or symlink destinations are refused before build/publication.
Chromium for Playwright 1.66.1 is revision **1260**.

```sh
# explicit network operation only when not already provisioned:
bash dist/linux/provision_chromium.sh --check     # verifies cache, offline
bash dist/linux/provision_chromium.sh --provision # explicit download via locked Playwright
# install into an isolated Python 3.12 environment/target (no system edits):
bash dist/linux/install.sh /absolute/owner-only/deskagent-venv
/absolute/owner-only/deskagent-venv/bin/deskagent doctor
```

Without network access, pre-provision the matching Chromium directory outside
the repository and set `PLAYWRIGHT_BROWSERS_PATH` (or keep the default
`~/.cache/ms-playwright/chromium-1260`). On development/CI hosts with a local
dependency overlay, `source <overlay>/browser-env` before running Chromium
tests; never check local absolute paths into the repository. For the Linux
X11 desktop lane source the isolated X11 overlay environment and set
`DESKAGENT_CUA_DRIVER` to the real path of the pinned CUA Driver binary. The
selected display must be an explicit local X display (for example `:99`) with
Xvfb/Xorg, a window manager, session D-Bus and AT-SPI; `doctor` reports exact
missing prerequisites instead of silently falling back.

### X11 and desktop prerequisites

- Python 3.12 and `uv` 0.14.0 (locked sync), or the hash-locked requirements
  plus the installed wheel.
- Debian packages for the desktop lane: `xvfb` (or an X11 session),
  a window manager such as `openbox`, `dbus-x11`, `at-spi2-core`,
  `libxi6`, `libxtst6`, `libxrandr2`, `libatspi2.0-0`, `libnss3`,
  `libasound2`, fonts/fontconfig. Chromium sandboxing requires user
  namespaces or a sandbox-capable Chromium installation; `--no-sandbox` is
  never used.
- The pinned CUA Driver 0.55.0 Linux x86_64 executable (see
  `profiles/desktop.json`, asset/executable SHA-256 pins) and an explicit
  `DESKAGENT_CUA_DRIVER` path outside the repository.
- Linux credential store: `secret-tool` (libsecret) for the journal digest
  key and provider credential, or `ANTHROPIC_API_KEY` for development. No
  credential is required for local reviewed skills or diagnostics.

## Commands and exit codes

```sh
deskagent doctor [--live] [--workspace DIR] [--json]
deskagent run --profile orders|workspace [--account NAME] [--origin URL] [--workspace DIR] [--headless] [--json]
deskagent skill run orders.search|workspace.create_draft [--account NAME] [--origin URL] [--workspace DIR] [--headless] [--json]
deskagent status [--json]
deskagent stop [--json]
deskagent review RUN_ID [--json]
deskagent purge --scope ID [--review-unresolved] [--json]
```

`--json` may appear before or after a subcommand and emits one stable,
sanitized JSON diagnostics object on stdout. Interactive prompts, pre-run
egress summaries and approval dialogs always use the same foreground trusted
TTY as the input (`/dev/tty` when stderr is redirected, never redirected
stderr or a file) and are never accepted from piped stdin, files, model output
or web pages. All dynamic preview fields (account, workspace/origin, slot
field metadata) are terminal-escaped, and sensitive goal/slot values are
hidden rather than displayed. `run` and `skill run` refuse to
start without a foreground TTY (the process must own the foreground terminal
process group). Sensitive goals and slot values are read with echo disabled
and never appear in argv or shell history; profile names are allowlisted and
`--profile` never accepts a file path. `orders` requires an explicit loopback
HTTP origin (`http://127.0.0.1:<port>`); `workspace` requires an absolute
owner-only workspace root (default `~/DeskAgentWorkspace`) that is outside the
private state root. Before typing `run` to confirm, the operator sees the
account, profile scope, allowed operations, expected verified outcome and an
explicit context-specific egress preview: local-only skills disclose zero
provider/network calls and which slot fields stay on-device; natural-language
runs name the Anthropic Claude Haiku 5.5 planner and enumerate the trusted goal
(masked/truncated up to 2048 chars), task/check metadata, each slot
field/content (query, dest, draft body; secret-masked up to 1024 chars), safe
observation and planning metadata that may leave the device.

Exit codes are shared with the macOS host status fixtures:

| Code | Meaning |
| --- | --- |
| 0 | VERIFIED (or diagnostics/status/review succeeded for a verified/none state) |
| 2 | invalid invocation (bad arguments/profile/path/run id) |
| 3 | BLOCKED (policy, permissions, storage, capability, no provider key, session locked, stop with no active run) |
| 4 | NEEDS_REVIEW (unresolved/uncertain actions or purge requiring review) |
| 5 | FAILED (unexpected runtime failure) |
| 130 | CANCELLED (operator confirmation declined, Ctrl+C, stop command, wall limit) |

`review RUN_ID` and `purge` return the corresponding run/review terminal code;
`doctor` returns 3 when a required check or unresolved receipt is blocked, even
though optional desktop-lane unavailability is reported as `unavailable` with
remediation. Skips/blocked platform checks are never reported as passes.

### Terminal states and safe approval surface

During a run the CLI emits concise states: `observing`, `planning`, `running`,
`waiting_for_confirmation`, `verifying`, `stopped` and `needs_review`. The final
report shows completed checks, pending uncertain effects and estimated vs
actual micro-USD cost. All identifiers, reasons and labels are passed through
terminal control-sequence and bidi-format escaping before display.

Commit/Rule-confirmation prompts are asynchronous and cancellable. On Linux a
fresh local challenge is shown with exact account, recipient, target, diff,
amount and masked resolved values; input echo and canonical mode are disabled,
queued typeahead is flushed before display, and the operator must type the
exact fresh phrase (for example `approve 4F2A` or `confirm B31C`). Enter alone
never approves; Escape/Ctrl+C trips the shared stop latch; denial, expiry,
stop or cancellation restores terminal attributes and invalidates the prompt
immediately. A late reply after stop/expiry/context change is discarded by the
controller and `PermitAuthority`. Linux local TTY semantics do not claim
hardware-level isolation from a malicious same-UID process that owns the
terminal; the Mac host uses native AppKit input isolation in addition.

### Local control socket, stop and status

A managed Linux run creates an owner-only 0700 runtime directory with a 0600
Unix socket (`~/.local/state/deskagent/run/control.sock`) and installs a
foreground-TTY Ctrl+C self-pipe handler. The socket accepts bounded JSON
messages (<=1024 bytes) with only `stop` and minimal `status` commands, checks
the peer UID with `SO_PEERCRED` (failing closed when unavailable/mismatched),
and never executes commands or returns raw goals/slots. `stop` latches and
fences the shared `StopController` synchronously before sending its
acknowledgement; it works independently of browser/workspace writes and closes
any pending local prompt. `status` returns minimal safe fields
(`state/status/profile/run_id/epoch/pid/stopped`). `deskagent stop` and
`deskagent status` from another terminal connect to this socket; after a run
finishes, `status` reads the private safe last-run record.

`doctor` verifies runtime, locked SDK versions, reviewed policy profiles,
0700/0600 storage permissions, journal unresolved receipts, pinned CUA Driver
identity, Chromium 1.66.1/revision 1260 sandbox configuration, workspace root
and optional X11 probe/foreground TTY. Offline browser checks report only
configuration evidence (`sandbox_launch: null`); actual local Chromium launch
evidence is collected only with explicit `--live`. It never opens a provider
connection by default. The `orders` profile accepts only the reviewed
explicit loopback origin `http://127.0.0.1:<port>` (no localhost/::1, path,
query, fragment or credentials). A provider
credential is optional: without one, local reviewed skills
(`skill run NAME`) and diagnostics remain available and natural-language
`run` fails closed as BLOCKED (`provider_credentials_unavailable`) without
attempting an alternate provider or any network call.

### Deletion, uninstall, restricting apps and credential rotation

- Stop any active run (`deskagent stop`) and review unresolved receipts
  (`deskagent review RUN_ID`). `purge --scope ID` applies the 7-day event /
  30-day resolved-receipt retention and refuses unresolved scopes unless
  `--review-unresolved` is given; unresolved receipts are preserved for manual
  reconciliation.
- Full local state deletion on Linux (after stopping runs): remove
  `~/.local/state/deskagent` (`chmod 700` audit the directory first). On macOS
  the equivalent path is `~/Library/Application Support/DeskAgent`; the app
  uninstaller can remove it with `--purge-data`.
- Uninstall the Linux operator package by removing the installed virtualenv or
  target directory; no system files or desktop permissions are modified.
- Restricting apps: on macOS use System Settings > Privacy & Security >
  Accessibility/Screen & System Audio Recording/Input Monitoring and review
  the signed host's app scope; DeskAgent never edits TCC or grants itself
  permissions. On Linux restrict which workspace root and loopback origin are
  passed to a run, and keep desktop control off unless an explicit isolated X11
  session/CUA Driver is granted.
- Rotate credentials: on macOS delete/replace
  `service=local.deskagent.host`, `account=deskagent.anthropic.api_key.v1` in
  Keychain Access (or use the host's Delete/Store Provider Credential menu).
  On Linux use `secret-tool clear service deskagent key
  deskagent.anthropic.api_key.v1` and store the new value through
  `secret-tool store ...` (stdin only) or rotate `ANTHROPIC_API_KEY` in the
  process environment. Never place credentials in CLI arguments or files.

### Self-test and limits

Use a foreground PTY with isolated `DESKAGENT_STATE_ROOT` for offline tests:
`make operator-test` exercises PTY subprocess runs, real disposable Toolkit
drafts, real loopback Chromium orders search when Chromium is provisioned,
mock natural-language routing, local approval acknowledgement timing,
unauthorized socket refusal, stop from another terminal, crash/restart and an
offline installed-wheel smoke. Live provider calls, physical desktop
monitoring and macOS hardware checks remain blocked on this host and are
reported honestly, never as passes.

### Ticket 14 learning commands

The ticket-13 `learn` commands are registered on the same Linux CLI parser
(see `docs/learning.md` for syntax). They remain lazy: importing/parsing opens
no store, socket, display or credential. Consent (`capture`), promotion
(`approve`) and `rollback` display a fresh foreground-TTY challenge phrase and
refuse piped/file input. Capture drives the real reviewed-skill
`OperatorSession` with `RuntimePorts.capture`; normal completion retains
value-free traces for 7 days (private 0700/0600 store under the stable state
root), interruption withdraws and purges immediately. `learn candidates` mines
captured demonstrations; `learn test` executes the real 10/5/5 disposable
Chromium replay backend (needs provisioned Chromium; `source
../.build-tools/browser-env` on the Debian development host, never commit local
paths); `learn approve` publishes a READY candidate atomically; `learn
disable` / `learn rollback` / `learn reconcile` / `learn withdraw --session ID`
cover lifecycle and reconciliation. Exact learned invocations use `deskagent
skill run <app.learned_name>` with zero cloud calls. `make eval-offline`
runs the release benchmark/reporting harness; `make eval-live OS=linux LIVE=1`
requires explicit opt-in, an X11 desktop, credentials and a durable spend cap
and is not run on this host.
