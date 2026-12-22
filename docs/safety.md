# Ticket 03 — permissions, redaction, emergency stop and egress

Ticket 03 adds the local safety boundary under `src/deskagent/safety/` and
`profiles/base.json`. Importing `deskagent.safety` does not open a display,
connect to a network, read credentials, start a watchdog or call a provider.
Watchdogs and platform bindings are created only by explicit constructors.

## Layout and commands

- `src/deskagent/safety/policy.py` — `classify(intent, task, surface) -> Decision`, immutable
  prohibitions, profile loading, effect upgrade rules, skill/batch member checks and display
  field derivation.
- `src/deskagent/safety/scope.py` — `Surface`, `TargetSpec`, `OperationSpec`, `MemberSpec`,
  content-flow enums, decision records and safety errors.
- `src/deskagent/safety/permit.py` — `authorize(intent, approval)`, `consume(permit, intent,
  epoch)`, RAM-only `Approval` and `Permit`, `PermitAuthority`, `TrustedLocalDisplay` and TTLs.
- `src/deskagent/safety/stop.py` — `StopController`, `DispatchGate`, `trip`, watchdogs
  (`LinuxX11Watchdog`, `NativeInputMonitorBridge`, `ManagedTerminalWatchdog`), lock/suspend/IPC
  fault hooks and resume rules.
- `src/deskagent/safety/redact.py` — `redact(obs, scope) -> SafeObservation`, safe-field and
  node filtering, local secret masking, raw-image masking/PNG egress and safe logging.
- `profiles/base.json` — reviewed base profile (deny default, policy revision 1).
- `src/deskagent/safety/__init__.py` — public exports.
- `tests/unit/test_safety.py` — ticket 03 named tests (owned by the delegated test writer).

```sh
make check
uv run --no-sync pytest tests/unit/test_safety.py -m "not live and not desktop"
```

For desktop tests from the repository root, source the isolated fixture environment first:

```sh
source ../.build-tools/desktop-env
```

That provides the isolated `Xvfb` and GTK wrapper used by the desktop fixture. The Linux XI2
watchdog needs `libX11.so.6` and `libXi.so.6`; if they are not system-installed, point
`LD_LIBRARY_PATH` or `DESKAGENT_LIBX11_PATH` / `DESKAGENT_LIBXI_PATH` at the overlay libraries.
The watchdog requires an explicit isolated display string (for example `:99`); it never reads
the ambient `DISPLAY` on its own. Only isolated Xvfb/fixture displays are used by tests; no test
or tool in this repository monitors the operator's real desktop or touches private apps.

The default `profiles/base.json` path is resolved through
`deskagent.resources.resource_path()`: source checkouts use the canonical root
file and installed wheels use the Hatch-bundled package copy under
`deskagent/_resources/profiles/base.json`. `make wheel-smoke` verifies the
wheel loads the reviewed policy outside the checkout without credentials.

## Policy classification

`classify(intent, task, surface)` is deny-by-default and intersects:

1. Immutable prohibitions (always enforced in code even if a profile tries to omit them):
   secrets entry by model, permissions changes, arbitrary shell, unauthorized domains, password
   fields, unattended login, protected OS surfaces, unregistered effects, untrusted destination
   slots, disallowed content flows and incomplete local approval display.
2. The reviewed profile (`profiles/base.json` or a supplied `PolicyProfile`/path), task
   `profile`/`allow`, active scope and account, target visibility/enabled metadata, operation
   registrations and requested reviewed rules. A profile may add restrictions; it cannot remove
   immutable ones or allow immutable-forbidden untrusted content flows.
3. `Surface` metadata supplied by the local driver/runtime. A page, DOM, model reply or skill
   cannot populate or widen this data.

Every non-`inspect` operation starts from `Intent.effect`, but policy can only upgrade the
actual effect: `inspect` is read; `fill` is draft unless an autosave/blur-autosave metadata
inherits its actual commit effect; clicking Save/Submit/Send/etc. is commit; pressing Enter or a
form-submit control inherits commit; unknown click semantics are commit. Reads in scope need no
registration. Reversible drafts require a registered `OperationSpec(effect="draft",
reversible=True)` (or a skill whose every member is a registered reversible draft). Commit
effects require a registered operation with known `effect="commit"` and a one-use approval.
Entering a secret/password field, permissions roles, terminal/shell, protected OS surfaces,
unattended login, unauthorized domains and untrusted destination bindings stop immediately.
Every member of a skill or batch is checked; a denied member denies the whole call.

Destination-authorizing slot bindings (account, recipient, path/file, rule, URL/domain, tool,
command, etc.) must resolve to `SlotOrigin.USER` slots. Screen, DOM, clipboard, OCR, email,
download and tool-result data are untrusted; they may appear only in explicit profile
`allowed_content_flows` (for example untrusted content into a reversible draft field), never as
a destination selector or through an immutable-forbidden flow (untrusted to OS/network/tool/file).
Skill/batch member operations must also be in the task allowlist for `run_skill` and any member
invocation. Local model context builders must keep untrusted data in separate structured
sections and must not interpolate it into system prompts.

A `Decision` records the actual effect, reasons, policy revision/digest, resource version, task,
epoch, canonical intent/operation digests, resolved values and exact display fields
(`account`, plus `recipient`, `target`, `diff`, `amount` when relevant). It is stored in RAM in
`DECISIONS` keyed by `action_id`; `authorize` consumes that record once.

## Approval, permit and writer-lock handoff

Typical approved flow:

```python
decision = classify(intent, task, surface)  # surface scoped to the active controller/account
if not decision.allowed:
    raise PolicyDenied(decision.reason)

prompt = begin_approval(intent)  # 30 s expiry, exact local display fields
operator_ui = TrustedLocalDisplay(authority)  # only the trusted local UI holds this object
approval = operator_ui.confirm(prompt, approved=True)
permit = authorize(intent, approval)  # rechecks everything, 250 ms RAM-only permit
gate = DispatchGate(controller, authority)
result = gate.handoff(intent, permit, start_dispatch)
```

- `Approval` is created in RAM by the trusted local display only after showing exact account,
  recipient, target, diff and amount when relevant. It binds canonical operation bytes, resolved
  values, resource version, policy revision/digest, task, epoch, 30-second expiry and a
  single-use nonce. `authorize` rechecks all of them (and reloads a file profile to detect
  revision changes) after confirmation; changed values, approval replay, expired approvals and
  wrong epochs fail and invalidate the approval. Approval is a distinct object from a permit.
  Neither `Approval` nor `Permit` can be serialized/copied (`TypeError`), and their `repr` omits
  nonces.
- `authorize` runs under `controller.handoff_lock`, rechecks the stop latch/epoch, and issues an
  opaque one-shot `Permit` valid for 250 ms (`PERMIT_EXPIRY_NS`). `consume(permit, intent, epoch)`
  atomically removes and marks the permit consumed before checking expiry/epoch/intent bindings,
  so a mismatch still burns the permit; double consume fails. Permits are never serialized or
  sent to a provider.
- `DispatchGate.handoff` holds the same writer lock while checking the latch/epoch, consuming the
  permit, recording an issued write and calling the synchronous start callback. `trip` takes the
  writer lock to set its fence, so no new dispatch can begin after the fence: a racing handoff
  either starts before the fence (reported as already issued) or sees the latch/revoked permit
  and does not start. `handoff_async` schedules a guarded task that rechecks the latch at its
  first boundary; drivers must call `controller.require_active(intent.epoch)` (or `controller.check`)
  again immediately before touching the OS. Already-delivered input cannot be recalled.

## Emergency stop, recovery and watchdogs

`StopController.trip(reason)` atomically increments the epoch, sets a thread-safe latch under
the dispatch writer lock, drains pending work, revokes live permits via authority hooks, signals
async waiters (`await controller.wait_stopped()`), cancels registered streams and releases only
locally held keys/buttons (`controller.key_down`/`button_down` tracked by the driver). It also
records issued writes for reconciliation; reconciliation never replays work. Late planner output
is discarded with `require_active`/`discard_late_reply`.

Resume requires a fresh single-use local command (`controller.issue_resume_command()`),
a new observation observed at/after the fence, healthy/revalidated watchdogs and advances to a
new epoch. Pending work was drained on trip and is never replayed. On watchdog loss, lock,
suspend or IPC disconnect the watchdog trips the controller and fails closed.

- **Linux X11 (`LinuxX11Watchdog`)**: opens an explicit isolated display with ctypes Xlib/XInput2
  (XI2), selects raw key/motion/button/touch events on `XIAllMasterDevices` and
  `XI_HierarchyChanged` on `XIAllDevices`, enumerates devices by ID/name, triggers on physical
  Escape and unexpected raw pointer/touch motion, ignores only exact configured
  `VirtualDevice(device_id, name, use?)` entries, and trips on unknown source devices,
  hierarchy/hotplug changes or X connection loss. `revalidate()` re-enables after operator
  revalidation; `health()` exposes interception/hotplug/origin flags. Drivers must block physical
  desktop actuation if interception is absent/unhealthy.
- **macOS-first native boundary (`NativeInputMonitorBridge`)**: a portable JSON-lines pipe to the
  native Swift monitor owned by ticket 09 (invoked from `DESKAGENT_NATIVE_INPUT_MONITOR` or an
  explicit command; minimal child environment, no inherited secrets). The Swift monitor registers
  a `CGEventTap`/HID physical Escape and unexpected pointer-motion monitor and emits:
  - first line `{"v":1,"type":"hello","backend":"macos-cgeventtap","input_monitoring_authorized":true,"interception_reliable":true,"input_origin_known":true,"device_hotplug_ok":true}`
  - `{"v":1,"type":"heartbeat"}` at least once per second (default timeout 1 s)
  - `{"v":1,"type":"event","kind":"escape"|"motion"|"hotplug"|"unknown_origin"|"lock"|"suspend"|"watchdog_lost"|"ipc_disconnect"}`
  - `{"v":1,"type":"revalidated","ok":true}` in response to Python's
    `{"v":1,"type":"revalidate"}`
  Python sends `{"v":1,"type":"arm","epoch":N}` and release commands
  `{"v":1,"type":"release","keys":[...],"buttons":[...]}`. Missing authorization, malformed or
  unknown messages, heartbeat timeout, process exit/EOF or IPC disconnect fail closed. Ticket 09
  supplies the native Swift executable at its documented fixture/monitor path; ticket 03 does not
  ship or claim a compiled macOS monitor.
- **Managed browser/tool-only mode (`ManagedTerminalWatchdog`)**: requires a foreground TTY
  (`os.isatty` and `tcgetpgrp == getpgrp`), installs a signal-safe Ctrl+C handler (pipe wakeup),
  and binds an owner-only Unix-domain local stop command (`send_local_stop_command(path)`). Any
  missing TTY, signal setup failure or socket failure fails closed.
- `WatchdogSupervisor` runs a dedicated daemon thread separate from HTTP/model processing,
  watches source health/heartbeats, detects Linux suspend gaps via `CLOCK_BOOTTIME` vs
  `CLOCK_MONOTONIC` drift, and exposes `report_fault`/`report_lock`/`report_suspend`/
  `report_ipc_disconnect` for OS integration. `close(trip_on_close=True)` fails closed unless the
  controller is already stopped; tests use `trip_on_close=False` only for teardown after a test
  has finished.

## Safe egress, masking and logging

`redact(obs, scope, frame=..., image=..., ...)` returns a `SafeObservation` (membership-safe,
non-raw `repr`, `to_dict()`/`encode()` for egress):

- It fails closed if the observation scope does not match or the profile is unavailable.
- Facts are egressed only if their key is in the profile safe-field allowlist (or caller trusted
  `safe_fields`); values are secret-masked and any remaining secret pattern drops the field.
- Hidden nodes (`visible=False`) and sensitive controls (password/secret/token/permission/
  keychain/terminal/protected roles or labels) are removed; actions are filtered to
  `safe_actions`; labels are masked (local secrets, canary/token patterns, ANSI/control escape
  sequences removed).
- Local secrets can be registered in RAM with `register_local_secret(value)` (and unregistered
  later) and/or passed as `secret_values`.
- Raw images (`RawImage`) are accepted only with matching issued `Frame` metadata belonging to
  a window in `scope.windows`. Sensitive/hidden node bounds and `redaction_regions` are blacked
  out; if `safe_regions` is supplied everything outside those regions is blacked out. The masked
  pixels are re-scanned for local secrets/canaries and encoded as PNG. Already-encoded images,
  missing/mismatched frames, unauthorized windows and unresolvable masking omit the image
  (`encoded_image is None`, `image_omitted=True`) and set `operator_help` requesting local help.
- `safe_log_record`/`log_safe` accept only allowlisted metadata keys, mask strings, truncate and
  never accept raw content/body/bindings/prompt/image fields. The safety modules themselves do
  not log raw content or secret failures.

## Verification and known limits

- Ticket 03 tests (including 1,000 randomized stop/permit/delayed-planner races and latency
  sampling) live in `tests/unit/test_safety.py`; `make check` excludes `live` and `desktop` by
  default. Run both `make check` and the named test file. On Linux, run the full named suite with
  the isolated fixture environment:

  ```sh
  source ../.build-tools/desktop-env
  uv run --no-sync pytest tests/unit/test_safety.py -m "not live" -q
  ```

  Linux CI explicitly installs `xvfb`, `libxi6` and `libxtst6` and runs
  `pytest tests/unit/test_safety.py -m "not live" -q` after `make check`, so the isolated
  Xvfb/XI2/XTest desktop tests execute instead of skipping. A missing `libXi.so.6` or
  `libXtst.so.6` is reported as BLOCKED/skipped, never as a pass.
- Latency reporting distinguishes **synthetic** injections into an isolated Xvfb display from
  **hardware** input. On this Linux host with the isolated Xvfb + XTest overlay, the 1,000-race
  test and both X11 desktop tests pass; ad-hoc/instrumented synthetic samples measured
  input-event-to-fence p95 ≈ 0.4–0.5 ms and fence-to-cancellation-visible p95 ≈ 0.2 ms (well
  under the 20 ms and 100 ms acceptance bounds). Those are synthetic Xvfb/XTest results, not
  physical hardware. No physical desktop is monitored, so hardware input-event-to-fence latency
  is reported as NOT MEASURED/BLOCKED until an instrumented supported host runs the real OS
  input monitor. Never treat a skip as a pass.
- The native AppKit/Swift input monitor and macOS platform checks are BLOCKED on this Linux host;
  the Python side implements and tests the JSON-lines boundary only. OS screen-lock events are
  reported via `report_lock`/native bridge events; this ticket does not implement a new Linux
  desktop lock daemon. Linux suspend detection is real via boottime/monotonic drift.
- Already-issued writes at the fence remain in `controller.issued_writes()` until reconciled;
  they are reported separately and are never replayed.
