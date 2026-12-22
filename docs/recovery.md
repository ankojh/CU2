# Ticket 11 — serialized execution, independent verification and recovery

Ticket 11 adds the unified runtime under `src/deskagent/runtime/`:

- `lease.py` — non-blocking OS user-session writer lock (`flock`, one writer for all
  lanes, released automatically on process death).
- `controller.py` — `run(task, ports, stop) -> RunReport`, port bundle
  `RuntimePorts`, capability ordering, routing across direct typed operations,
  explicit/reviewed skills and the single cached planner, terminal reports and
  per-run timings.
- `executor.py` — `execute_one(template, observation, ...) -> Receipt`,
  single-step/batch planning, policy classification, approval/permit handoff,
  journal transitions, stop/cancellation handling and unknown-write reconciliation.
- `verify.py` — independent named-reader verification, bounded event waits,
  50/100/200/400 ms polling up to 2 s (5 s for navigation), strict verdict
  freshness/evidence validation and image-hash refusal.
- `recover.py` — `recover(scope) -> list[Issue]` and `recover_with_report`,
  crash reconciliation that never replays unknown writes.
- `tests/integration/test_controller.py` — ticket-11 acceptance suite
  (`make controller-test`).

Importing `deskagent.runtime` performs no provider call, opens no display or
credential and creates no journal or lock file. Files/processes are opened only
by explicit `run`/`recover`/constructor calls.

## Commands

```sh
make check
make controller-test
make browser-test        # now includes ticket 10 browser cases in test_knowledge_lanes.py
make wheel-smoke
```

For real Chromium checks, provision the locked Playwright Chromium once
(`uv run --no-sync playwright install chromium`) or source your local
Chromium dependency environment, then run:

```sh
make controller-test
make browser-test
```

Optional isolated X11 desktop checks require the portable Xvfb/GTK/CUA
environment described in [docs/desktop.md](desktop.md) and an executable
pinned `DESKAGENT_CUA_DRIVER` path outside the repository (see
[docs/macos.md](macos.md) for the macOS release identity).

`make check` stays offline and excludes `live`, `desktop` and `browser` markers.
`make controller-test` runs ticket-11 tests with `-m "not live and not desktop"`
(fake-fault, contention, real disposable Chromium and Toolkit workflows and
macOS-driver-through-ports checks run in CI after Playwright Chromium install).
Skip is never counted as a pass.

## Port bundle (`RuntimePorts`)

`run(task, ports, stop)` accepts a `RuntimePorts` dataclass (or compatible
object) and a `StopController` (recommended) or cooperative `StopToken`.
Important fields:

| Field | Purpose |
| --- | --- |
| `scope`, `driver` | validated local scope and primary lane driver |
| `registry`, `readers`, `lane_drivers` | composite contract registry, per-reader cross-lane drivers and optional tool/browser/desktop lane map |
| `journal` | ticket-04 `Journal`; when the driver owns a journal (Toolkit) it is the only receipt writer and no second journal may be configured |
| `planner`, `planner_factory` | prebuilt scripted/`AnthropicPlanner` or factory called with `run_id`, `journal`, `controller`, `stop`, `clock` |
| `knowledge`, `skill_runtime`, `explicit_skill`, `skill_driver` | ticket-10 reviewed skill execution |
| `direct_step`, `direct_steps` | trusted local direct operation/UI step (zero provider calls) |
| `approval_provider`, `confirmation_provider`, `predispatch_check`, `grant_provider` | trusted local review hooks; all are rechecked after awaits, policy reclassification, task/binding digest, grant/rules and the pre-dispatch fresh read |
| `surface_provider`, `frame_provider`, `safe_observation_provider` | trusted metadata overrides; concrete browser/toolkit/desktop drivers supply their own `policy_surface` |
| `reconciler`, `recovery_reconciler`, `skill_reconciler` | independent reconciliation callbacks for unknown writes and skills |
| `lease_path`, `lease` | OS lock path (default per-user runtime/data directory) |
| `budget`, `budget_caps` | ticket-04 budget tracker/caps; default caps are $0.25, 60 provider requests, 150 primitives, 180 s active time |
| `sleep`, `event_bus`, `verify_wait_ns`, `navigation_wait_ns`, `approval_timeout_ns`, `hard_wall_ns`, `max_cycles`, `checkpoint` | deterministic test hooks and limits (30 s approval expiry, 10-minute hard wall) |

Concrete drivers must share their `StopController`/`PermitAuthority` with the
controller (`driver.controller`/`driver.authority` are adopted automatically);
a supplied `stop` controller must be the driver's controller. For external
approval providers using `begin_approval`/`TrustedLocalDisplay`, pass the same
`PermitAuthority` through `ports.authority` or use the driver's authority.

## Precedence and stepping

1. `run` validates the task/scope, acquires the non-blocking session lease,
   reconciles unresolved receipts for the scope before any mutation, checks the
   operator task profile, registered trusted readers/fields/expected slots and
   optional capability checks, then observes the narrowest applicable surface.
2. If all task checks already pass on fresh independent evidence, the run
   returns `VERIFIED` with `noop=True`, zero dispatches and zero provider calls.
3. Routing is deterministic (no LLM routing): trusted `direct_step(s)` first,
   then a unique trusted `explicit_skill`, otherwise the single planner.
   Allowed capabilities are listed tool, browser, native desktop. Lane switches
   (for example a tool `invoke` while another lane was primary) require a fresh
   scope validation and observation.
4. Planner proposals are validated in full against the redacted safe
   observation, issued targets, authorized typed slots, registrations and
   frame pixel bounds before any dispatch. Natural-language skill offers are
   capped at three compatible candidates; a planner may only select an offered
   candidate.
5. Each step resolves through the real driver (sync or async `resolve`) and
   preserves the driver's returned `Intent` identity (action id, op, target,
   bindings, effect, deadline) after local authority equality checks. A
   fallback surface exists only for in-memory fake drivers; concrete drivers
   supply `policy_surface`.
6. The guard order is shared across planner/direct/skill paths:
   stop/epoch -> wall/active/primitive budget -> trusted checks/profile/caps ->
   fresh observation (max 5 s without a fresh identity check) -> resolve ->
   `classify` -> grant/rules -> approval (active clock paused, 30 s expiry) ->
   recheck stop, task/binding digest, grant, policy operation bytes and
   approval binding -> fresh trusted read within 250 ms of dispatch (writes) ->
   journal `PREPARED -> ISSUING` -> one-shot permit authorization/consumption
   under the handoff lock -> single driver dispatch -> `ACK`/`UNCERTAIN` ->
   bounded independent verification -> `VERIFIED`/`FAILED`/`BLOCKED`.
7. Concrete browser/toolkit/desktop drivers consume their own one-shot permit
   through their ticket-03 `DispatchGate`; the executor never consumes a second
   time. Simple/fake drivers are consumed once by the executor before dispatch.
   Toolkit owns its journal and receipt transitions; for other drivers the
   executor is the single journal writer.

## Batches and stale state

Proposals with more than one step must share one surface/revision, contain only
reads or known reversible drafts, and can never contain a consequential
(`commit`/approval-gated) operation. A batch aborts and drops remaining steps
when an earlier operation changes the driver observation state (navigation,
modal, structural/focus change), when the grant changes, or when an effect is
unknown. STALE/AMBIGUOUS results take one fresh observation and replan; two
identical `(surface, operation, target, check)` failures pause the run as
`BLOCKED` (`paused_repeated_failure`), and exceeding `max_cycles` returns
`BLOCKED` (`loop_exhausted`).

## Verification

`verify.py` rejects wrong `check_id`s, stale or future verdict timestamps,
missing evidence refs, unregistered readers/fields, unsupported expected slots
and image/hash-only checks (which can trigger an observation but never prove
success). Initial `PASS` requires `evidence_ref` and an observed timestamp at or
after the dispatch boundary. Polling waits briefly for matching state events on
a bounded event bus, then sleeps 50/100/200/400 ms (repeating 400 ms) up to
2 s, or 5 s when navigation is indicated, all capped by the task deadline and
hard wall limit. Missing UI feedback or a failing independent check never
produces `VERIFIED`; irreversible commits with failed/unverifiable post-state
return `NEEDS_REVIEW`, while reversible/read failures become terminal `FAILED`
receipts and are replanned at most once before the repeated-failure pause.

Finish proposals are accepted only when every task-level reader passes on fresh
state; one repair attempt with a safe failing code is allowed, then the run
pauses as `BLOCKED`. Skill runs are independently re-verified against the
original task checks before a verified report is returned.

## Unknown writes, recovery and crash safety

- A driver `UNKNOWN` result, exception after dispatch, or stop/cancellation
  after dispatch records `UNCERTAIN` (never `VERIFIED`) and stops the batch.
  Reconciliation uses the original driver/target (including Toolkit's
  attribution check), an explicit trusted `reconciler`, or a fresh independent
  check. Only proven completion becomes `VERIFIED`; proven absence is recorded
  as a terminal failure and is **not** replayed in the same run (a new run with
  fresh operator/planner approval is required); anything else enters durable
  `BLOCKED` manual review / `NEEDS_REVIEW`. Missing feedback is never evidence
  of absence, and unknown writes are never replayed automatically.
- Reconciliation proof values are parsed strictly and fail closed. Only an
  explicit `verified`/`complete` claim (or `confirmed is True`) with a safe
  `evidence_ref` can prove completion, and only an explicit `absent` claim (or
  `proven_absent`/`absent is True`) with safe evidence can prove absence.
  Transport success (`status: ok`), `failed`, possible/unknown effects,
  missing/non-safe evidence, non-boolean flags, contradictory verified+absent
  signals, contradictory effect values (`verified` needs `confirmed`;
  `absent` needs no effect) and mismatched `action_id`/`receipt_id` are
  rejected. A driver-owned reconciler (Toolkit) is accepted only when its
  result has `confirmed` effect with safe evidence and the matching durable
  journal receipt (same action id, state `VERIFIED`, same evidence ref) is
  independently re-read after reconciliation; failure to confirm leaves the
  issue in review.
- `recover(scope)` abandons `PREPARED` receipts, then evaluates
  `ISSUING/ACK/UNCERTAIN` with an optional reconciler. Unsafe/unproven receipts
  move to `BLOCKED` with `manual_reconciliation_required`; A crashed worker
  that died while a receipt was `ISSUING` (for example an Xlib fatal I/O exit)
  therefore leaves an issue requiring review and is never replayed. `BLOCKED`
  receipts require explicit `operator_review=True` to resolve. Recovery never
  mutates after a stop/cancellation latch is set.
- The per-user lease (`lease.py`) is an exclusive non-blocking `flock` on an
  owner-only lock file (`0600`, symlink refusal, hard-link `nlink != 1`
  refusal before any chmod/truncate, directory ownership and permission
  checks). A competing worker process fails closed with `BLOCKED`
  (`session_locked`) before observation or mutation. The kernel releases the
  lock on process death, so a stale file never blocks a future run; the
  controller still releases it in `finally` on normal completion, stop,
  timeout and asyncio cancellation.
- A caller-supplied `SessionLease` must be live and is exclusively claimed by
  one run at a time. A released lease or a second concurrent run sharing the
  same instance fails closed as `BLOCKED` (`session_locked`) with zero
  observation/mutation; the finishing run releases only its claim, leaving a
  caller-owned lease held (and claimable again) until the caller releases it.
  Attempting to release a lease while a run holds its claim is refused.
- The default lock path resolves the account home through the password
  database (`pwd.getpwuid`, never ambient `HOME`): `Library/Application
  Support/DeskAgent/session.lock` on macOS and
  `.local/state/deskagent/session.lock` on Linux. A macOS host such as
  `mac/DeskAgent/App.swift` launches each worker with a different `HOME`, so
  ticket 12 must also configure a stable shared data/journal root resolved the
  same way (for example explicit `~/Library/Application Support/DeskAgent`
  derived from the account home) rather than relying on per-worker `HOME`.

## Stop and cancellation

`StopController.trip` latches the stop fence; the executor checks it before
every resolve/classify/approval/journal/authorize/dispatch/verify boundary and
the shared driver gates check it at the concrete input boundary. Provider I/O
and observation are run in separate event-loop tasks beside a stop-wait task;
a stop cancels the in-flight provider/observation task and discards any late
reply (epoch check after every await). A dispatch already handed to the driver
is never cancelled mid-call; it is awaited under a shield, treated as an
already-issued write, and left unresolved (`ISSUING` -> `UNCERTAIN` or `ACK`)
with an outstanding action rather than verified after the fence. External
`asyncio` cancellation is handled the same way and the lock is released in
`finally`. A stop before handoff records `FAILED` with no effect. Stop/cancel
reports are `CANCELLED`, with outstanding actions listed separately.

## Async wakeups, timers and the ticket 12 UI contract

Every potentially unbounded await (approval/confirmation callbacks, prechecks,
driver observe/read, planner I/O, checkpoints and verification reads) runs in
its own asyncio task raced against the stop latch and a real monotonic timer.
When the timer wins, the operation task is cancelled and awaited for only a
bounded cleanup grace (0.25 s; an issued dispatch gets a 1 s grace before
cancellation); a callback that ignores cancellation is detached rather than
awaited forever. A global run watchdog additionally fences the controller at
the hard wall limit and active-time budget even if an operation ignores the
deadline passed to it. Direct/planner/skill approval and confirmation waits
pause the active clock while wall/lifetime timers continue, with a bounded
permitted-pause budget (approval timeout/conservative hard-wall cap). The
driver-bound Intent deadline is resolved with that permitted pause included,
so the exact driver-returned Intent (action id, target, epoch, revision,
resource/bindings and deadline) is preserved unchanged through policy
classification, fresh-context revalidation, confirmation/approval, journal
issuance and one-shot authorization/consumption; the concrete driver never
receives an intent whose bound deadline omitted the permitted pause. Actual
execution remains capped at the step timeout (5 s active for reviewed skills
and direct/planner templates) plus the hard wall via the controller's issued
operation fence; genuine overruns fence stop, leave `ACK`/`UNCERTAIN` rather
than `VERIFIED`, and are never replayed. Skill approval/confirmation callbacks
run behind the same trusted pause/expiry wrapper (configured
`approval_timeout_ns` or 30 s, hard wall, independent stop); blocked callbacks
return `approval_expired`/`confirmation_expired`/`wall_limit_exceeded`/
`budget_exhausted`/`stop_latched` as appropriate. Ticket-10 `SkillExecutor`
direct use (outside the controller wrapper) keeps its original deadline
semantics and timeout tests.

Async contract for ticket 12's trusted local UI and operator runtime:

- Approval and confirmation providers must be `async`/awaitable (or fast
  non-blocking sync functions), must never block the event loop or wait on a
  thread that cannot be cancelled, and should respond to `asyncio.CancelledError`
  by hiding/releasing their local prompt immediately. They must not suppress
  cancellation or retry after it. An approval/confirmation returned after a
  stop, deadline, epoch change, review change or expiry is discarded; a late
  UI reply can never revive dispatch.
- The UI should observe cancellation from the awaited provider call (or its own
  local timer) and close the sheet/menu-bar prompt; it must not show a stale
  approval after the run reports `BLOCKED`/`CANCELLED`/`NEEDS_REVIEW`.
- Driver observe/read, planner I/O and precheck callbacks receive deadlines and
  must honor them cooperatively; the controller's outer timer cancels them
  regardless, but leak-free cleanup (closing transports/pages/helper
  processes) remains the driver/provider's responsibility.
- Pre-dispatch waits (observation, resolve, approval, confirmation, prechecks,
  fresh read, journal writes before dispatch) are cancellable with zero
  effect. Once a write has been handed to the driver it is an issued
  operation: stop/deadline/cancel fences the controller and trips the driver
  stop gate, waits the bounded grace for the driver to return an honest
  result, then cancels; the durable receipt stays `ACK`/`UNCERTAIN` (never
  `VERIFIED`), is listed in `outstanding_actions`, and is never replayed.
- Do not call blocking driver/UI operations on the input-watch/event-tap
  thread; marshal only tiny stop signals there. Use the reset-safe local
  prompt with exact displayed values and `asyncio` awaiting, not `time.sleep`
  or synchronous input().

## Budgets, timings and reports

All ticket-04 caps are enforced: provider cost reservations and request counts
(including planner retries), 150 primitives (every planner/direct dispatch and
skill primitive), 180 s active time (paused only while waiting for local
approval) and the 10-minute hard wall limit. Approval expiry runs separately at
30 s. `RunReport` is safe JSON-serializable (`to_dict`) and carries run/task ids,
terminal status (`VERIFIED`, `BLOCKED`, `CANCELLED`, `NEEDS_REVIEW`, `FAILED`),
safe reason, safe evidence refs, receipts, verdicts, confirmed/estimated/total
micro-USD cost, provider requests, primitives, active/wall nanoseconds,
per-stage monotonic timings, planner/dispatch counts, `noop`, outstanding
actions, clarification text (masked/truncated) and the ordered guard trace.
No raw slots, prompts, files, screenshots or secrets are stored in reports.
The journal run row is ensured for every controller run (including verified
no-ops) and `finish_run` binds its durable `runs.state`/`terminal_code` to the
actual terminal report: `VERIFIED -> COMPLETED/OK`,
`CANCELLED -> ABORTED/INTERRUPTED`, `BLOCKED -> FAILED/BLOCKED`,
`NEEDS_REVIEW -> FAILED/UNCERTAIN`, `FAILED -> FAILED/REFUSAL`. Earlier
verified receipts never make a later cancelled/failed/needs-review run report
`OK`.

## Operator integration notes for ticket 12

- The CLI should call `deskagent.runtime.run(task, RuntimePorts(...), stop_controller)`
  on a foreground event loop and render `RunReport.to_dict()` status/reason/cost
  states (observing, planning, running, waiting for confirmation, verifying,
  stopped, needs review). Exit codes: 0 `VERIFIED`, 3 `BLOCKED`, 4
  `NEEDS_REVIEW`, 5 `FAILED`, 130 `CANCELLED`.
- Build one shared `StopController`/`PermitAuthority` and pass it to the driver,
  `RuntimePorts.controller/authority`, and the local approval surface. On
  macOS, construct `CuaDriver(probe=create_platform_probe())` and inject it via
  `RuntimePorts` (the runtime core has no platform imports); use
  `MacHostBridge.from_inherited()` for trusted approvals/stop in 12 and route
  approvals through the signed host's native sheet, never a web surface.
- Use `ports.approval_provider` to show the exact local display and return a
  ticket-03 `Approval`; `ports.predispatch_check` / `grant_provider` can perform
  trusted local revalidation after review. A changed value, profile, task or
  expired/denied approval yields zero dispatch.
- On `NEEDS_REVIEW` or unresolved recovery issues, present the outstanding
  action ids safe refs and require explicit operator reconciliation before a
  new run; never auto-replay. On `BLOCKED session_locked`, show the existing
  worker/stop command rather than retrying in a loop.
- Trusted precheck callbacks fail closed: `capabilities_check`,
  `profile_check` and (when supplied) `predispatch_check` must return the
  boolean `True`; `None`, falsy values and any non-boolean truthy object are
  refused (`capabilities_unavailable`/`unknown_profile`/`predispatch_check_failed`)
  with zero dispatch.
- Run `recover(scope, journal=journal, reconciler=...)` at operator startup
  before accepting a new task. `doctor` should report unresolved receipts as
  blocked with exact review action. Stop/status local socket commands should
  call `StopController.trip(...)` / `run(...)` status only, not execute work.

## Verification notes and limitations

Verified offline on Debian Linux x86-64 (CPython 3.12) with isolated temporary
directories, deterministic clocks/fakes, the real official Anthropic SDK with
`httpx2.MockTransport` (no network/provider call), real disposable Chromium
fixture, real disposable Toolkit workspace and the repository's wildcard
browser/tool fixtures. Commands and pass counts are recorded in the ticket 11
handoff.

- Live Anthropic/Haiku calls and latency/cache billing are BLOCKED/NOT RUN here
  (no test credentials; no paid calls). The controller is exercised with the
  real SDK against a mock HTTP transport and with the scripted planner.
- Native Apple-silicon macOS 14+ execution of the AppKit host/fixture and
  macOS desktop lane is BLOCKED/NOT RUN on this Linux host (no macOS machine).
  Core runtime imports no platform modules; `CuaDriver`/`MacOSProbe` are
  injected through ports and the driver-team boundary tests cover the macOS
  port contract. Physical desktop input/latency is not claimed.
- Real isolated X11 CuaDriver checks require the external x11 overlay and
  `DESKAGENT_CUA_DRIVER`; they are not part of the default controller-test
  selection. No physical desktop, real user credentials, ambient profile or
  paid provider was touched.
