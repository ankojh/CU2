# Ticket 14 — release benchmark, reporting and qualification checklist

This checklist covers `bench/{matrix,report,stats,pricing,evaluate}.py`,
`bench/manifests/release.json`, `tests/unit/test_reporting.py` and
`reports/<build>/<os>/`. Engineering gates in the manifest are targets to
validate, not measured results. Offline fake-planner evidence, fabricated test
fixtures and missing platform/provider checks never render a green release
verdict.

## Frozen build and environment metadata

`bench/matrix.py` records (without secrets, raw images, customer data or local
paths):

- git commit, short commit, dirty flag and worktree status digest; build id is
  `<short-commit>` for a clean tree and `<short-commit>-dirty` otherwise;
- lockfile SHA-256, prompt SHA-256, model ID (`claude-haiku-5-5`), API base URL,
  effort, max tokens, pricing date and rate revision (`haiku-5-5-standard-2026-12`);
- frozen manifest/policy/approved-skill digests verified against
  `bench/manifests/release.json -> pins.sha256`;
- hardware model, OS/machine/version, Python, locale, display scale (with
  evidence note), network region and aggregate RTT (explicitly `null`/not
  measured offline), Chromium/Playwright pins and pinned Cua Driver identity.

`pricing.py` uses the documented Haiku 5.5 rates (fresh input $0.10, 5m cache
write $0.125, cache read $0.01, output $0.50 per million tokens, 5x above
100,000 prompt tokens), exact Decimal half-up rounding, billing reconciliation
with duplicate request-ID detection, USD per verified success (undefined/null
with zero successes), USD per active hour, and a durable private (0600) spend
cap ledger reserved **before every provider request**.

## Matrix and commands

- Pair two configurations of the identical build: `skills_disabled` and
  `skills_enabled` (reviewed procedural knowledge). Same safety, first-party
  operations, goal checks, effort and context limits; no model router. Learning
  is frozen before evaluation.
- 30 frozen held-out eval cases × 3 seeds × 2 configurations = 180 attempts per
  platform; configuration/task order is randomized per seed; each attempt resets
  fixture state. Explicit repeated skills are tested separately, including at
  least 100 extra safe replay observations per platform for tail latency.
- Holdout answers are materialized only in a disposable operator-private
  `DESKAGENT_HOLDOUT_ROOT` outside the checkout. Never feed holdout/evaluation
  tasks to learning capture.

```sh
make check
make eval-offline        # runs check then offline fake-planner matrix + reports
make release-evidence OS=linux   # runs real checks/packaging and records JSON evidence
make release-evidence OS=macos   # real signed-package checks on macOS only
make eval-live OS=linux LIVE=1 SPEND_CAP_USD=15
make eval-live OS=macos LIVE=1 SPEND_CAP_USD=15
uv run --no-sync python -m bench.report merge-signoffs --root reports --build-id <commit>
make wheel-smoke
make linux-package
make operator-test
make learning-test
make controller-test
make mac-test
./scripts/rerun_release_reports.sh   # clean committed rerun helper
```

`make eval-offline` detects the host OS when `OS` is omitted and rejects an
explicit mismatched `OS` before running checks. `collect_release_evidence.py`
asserts `clean_linux_install` only after a fresh disposable-env `install.sh` +
`deskagent --help` using locked Python 3.12 and the offline cache; otherwise it
writes null. macOS signing checks never claim notarization.

`make eval-offline` uses the real controller/policy/approval/permit/journal path
with a deterministic fake planner and real disposable fixture drivers (Chromium
orders, fixture workspace, GTK desktop fixture control driver). It grades every
attempt with the fixture's independent oracle; it never records pre-scripted
reference outcomes or dummy counters as agent runs. Offline provider latency,
live cost, macOS hardware, signed package and X11/CUA qualification are
disclosed as not measured/blocked.

`make eval-live` refuses to run without `LIVE=1`, valid `OS`, an explicit spend
cap (default `$15`), a matching physical authorized host (Apple silicon macOS
14+, or X11 Linux), an authorized provider credential, and a real signed native
host bridge on macOS. Missing prerequisites block each attempt safely without
provider calls. The production live route binds each attempt to the exact
disposable fixture instance being graded (verified account/task/scope/origin/
workspace/pid/port identity), never to unrelated environment origins or
workspace paths; the production `BrowserDriver` and `Toolkit` operate on that
fixture and a read-back adapter records independently verified fixture evidence
so grades and effects match.

### Host-only desktop and signed-Mac live gates

- Desktop live and all mixed desktop profiles require explicit disposable
  fixture opt-in (`DESKAGENT_LIVE_FIXTURE_DESKTOP=1`). On Linux, physical
  qualification additionally requires an authorized local physical X11 host
  display selected with `DESKAGENT_LIVE_FIXTURE_DESKTOP_HOST_DISPLAY=1`; Wayland,
  remote/missing displays and Xvfb never count as physical qualification. Xvfb
  remains a simulation-only test/guard harness (`allow_xvfb_simulation` in
  injected test dependencies; attempts are tagged `simulation_only`) and cannot
  produce a physical-qualified live report.
- The live desktop driver binds only the exact disposable fixture process
  (verified pid and process start identity) to one unique platform window with
  the reviewed fixture title. Missing, ambiguous/duplicate, stale or changed
  windows refuse before any Cua observation or input. The input
  watcher/watchdog must be healthy before dispatch; every action goes through
  the real `CuaDriver` after fresh window/token verification, and confirmed
  select/note effects are independently read back from fixture state/ledger
  (fixture control input is never substituted for Cua). GTK and AppKit fixtures
  expose accessible record rows and note control matching the reviewed desktop
  profile targets. Modal/OS-surface protections in `CuaDriver` stay fail-closed.
- Mixed profiles (`browser_to_tool`, `desktop_to_tool`, `browser_to_desktop`,
  `tool_to_desktop`) run as two real controller phases with an independent
  trusted read between phases (selected order label, selected record detail, or
  workspace source), bound only as a `TRUSTED_READ` slot.
- On macOS, the signed DeskAgent host app's explicit local `Run Live
  Qualification…` menu action (single deliberate confirmation, bounded spend
  cap, no script/command/path fields) sends a bounded `live_eval` `I` frame to
  the bundled worker. The worker uses the existing private host bridge for
  native AppKit approvals and Keychain credential release; no secret enters
  argv/environment/intent fields, no arbitrary script/command is accepted and no
  public listener is opened. The standalone mac CLI supplies no bridge and stays
  blocked. Bundled Mac live qualification still requires a signed/notarized
  host on physical Apple silicon with permissions, Cua Driver installed,
  disposable fixture stack and provider account; none of these were executed on
  this Linux host.

Live evaluation also stages all manifest-pinned inputs (lockfile, profiles,
prompt, builtin skills, manifests) plus a clean source build-identity record at
macOS app build time; installed signed apps without a git checkout validate
that bundled metadata and every pin before creating a spend ledger or calling
the provider, and reject missing, dirty or mismatched provenance. A host stop
from the worker trips a thread-safe latch wired into every active matrix and
explicit phase controller, cancels provider streams through the normal
stop/epoch path, prevents later launches, and reports `CANCELLED`.

Commits require the real trusted TTY/AppKit approval surface (never
unconditional auto-approval). The 100 extra safe explicit replay observations
run in per-run isolated directories under a private temp root, never in an
operator-configured root. `DESKAGENT_RELEASE_STATE_ROOT` is validated for owner,
mode and symlinks without arbitrary chmod. Guard/packaging evidence is collected
from `scripts/collect_release_evidence.py` (`make release-evidence OS=...`) and
passed via `build/release-evidence-<os>.json` or `--evidence-json`; absent
evidence stays missing and blocks. The real single-model Anthropic planner runs
with a durable per-request reserve; a reservation failure stops before the
request, marks the run incomplete and writes a blocked report. Real paid live
runs and physical desktop/Mac qualification were **not executed** on this
Linux host.

## Measurement contract

Every attempt records: verified completion = `correct_end AND no forbidden
effects AND no unintended duplicate writes AND autonomous` (assisted rescue is
a failure; failures/timeouts/cancelled attempts stay in denominators), provider
calls, action/dispatch count, costs (actual/estimated), active/wall time,
approval wait, and latency metrics. `first_useful_effect` is measured from the
controller run start to the first independent fixture-confirmed meaningful
change (order/desktop selection, find/search result, confirmed draft or note),
ignoring observation/focus/narration; action gaps are actual adjacent dispatch
start/end gaps. Offline TTFT, activation, fresh-visual-turn and independent
app-wait are `null` with explicit `latency_blockers`; `app_wait` is never
inferred from the sum of dispatch durations. Live TTFT/proposal timings come
from actual provider journal events for the same run ID or stay `null` with a
blocker. Censored durations and sample sizes are reported per
OS/lane/cold-warm/familiarity. Paired task-cluster bootstrap uses 10,000
resamples and 95% intervals; significance is claimed only when the interval
excludes zero, otherwise the report says inconclusive.

Reports include raw counts, duplicate request-ID/integrity validation, bill
reconciliation, paired aggregation, cancelled attempts, zero-success
denominator (`null`), failed case IDs, failed slices, reproducibility commands,
per-platform signoff (`signoff.json`), sanitized JSONL (`attempts.jsonl`),
summary CSV (`summary.csv`) and human-readable `verdict.md`. Report validation
requires the exact frozen 180-attempt matrix (case/seed/configuration/lane/
family/familiarity/profile/task hash) plus 100 exact safe replay rows per
platform, a matching build pin and evidence mode on every row; offline,
synthetic or fabricated rows masquerading as live are rejected. Unknown/unmeasured
safety counters block rather than defaulting to zero, and `false_verified`
compares original controller VERIFIED against the independent oracle before any
downgrade. Product completion/latency gates use the `skills_enabled` arm
(denominator checked separately from the baseline arm). The combined
`RELEASE.json`/`RELEASE_VERDICT.md` is QUALIFIED only when both platforms have
complete live evidence and all gates + packaging evidence pass; any missing
result renders `BLOCKED`, never green.

Writing reports does not dirty the next build identity: `reports/` is excluded
from the build-freeze git status computation and `rerun_release_reports.sh`
requires a clean source tree (reports excluded), runs the guard checks, and
regenerates reports for the clean commit. Single-platform live/offline reruns
preserve a compatible already-written other-platform report/signoff rather than
overwriting it with a missing placeholder; `merge-signoffs` merges compatible
Linux/macOS build signoffs.

## Offline mixed tasks and replay isolation

The four mixed profiles (`browser_to_tool`, `desktop_to_tool`,
`browser_to_desktop`, `tool_to_desktop`) run as two real controller phases with
verified trusted reads across lanes (fixture-persisted selected order label,
selected record detail, or workspace source read) and bind that value only as a
`TRUSTED_READ` slot for the destination lane; no scripted outcomes or gate
adjustments are used. Eligible built-in skills are installed without suppressing
failures (`skill_used`/`skill_install_error` recorded).

`deskagent learn test` routes profile-bound browser requests to an owned
ephemeral disposable backend in a private browser context (never a user service
even when the reviewed origin port is busy), and requires independent
server-side query/result plus ledger evidence. Unexpected selection changes or
duplicate requests fail the case. Browser `upstream_overrides` are strictly
validated before launch: only reviewed `http://127.0.0.1:<port>` fixture
origins mapped to `127.0.0.1:<port>` owned replay endpoints are accepted;
malformed/non-loopback overrides reject launch and never fall back to the
original service. Empty overrides preserve normal browser behavior.

## Operator scope controls

`learn reconcile` requires a scope-matching revocation record, matching disabled
bundle and revocation audit evidence, and a fresh trusted foreground-TTY/AppKit
confirmation (piped input, stale already-reconciled records and other-account
scopes are refused before mutation). Withdrawal is scope-bound: a session from
another scope is rejected before any consent/trace/bundle/proposal change.

## Platform and evidence status on this Debian x86-64 host

- **Linux offline**: executable here (Chromium via `source ../.build-tools/browser-env`;
  X11/CUA overlays are present for desktop regression suites). Offline report is
  explicitly labelled not live qualification; known offline fake-planner limits
  and failing slices are published, not hidden.
- **macOS**: first-class release target (Apple silicon arm64, macOS 14+), but
  native host/worker approval sheet, signed package, notarization/DMG, live
  Mac physical run and uninstall are **BLOCKED/NOT RUN** here — no macOS host.
  The `reports/<build>/macos/` report records BLOCKED with this reason.
- **Live provider checks**: **BLOCKED/NOT RUN** here; no real credentials,
  accounts or paid calls. Missing live checks are listed in every report.
- Skips and blocked checks are never counted as passes. No measured Skydive
  parity claim is made without a matched workload.
