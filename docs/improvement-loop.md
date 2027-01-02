# CU2 Recurring Computer-Use Improvement Loop

A privacy-first, stdlib-only Python 3.12 telemetry, analysis, bounded-cache, and
isolated candidate-branch loop designed to run on the Mac mini while ingesting
content-free run timing metadata from enrolled macOS hosts (starting with `bmbp`).

> **Scope note:** All runtime modules under `src/deskagent/improvement/` use the
> Python 3.12 standard library only (zero third-party dependencies). Only the
> optional `bench-cache` subcommand imports `deskagent.learning.normalize`.

## Architecture & Data Flow

```text
BMBP (macOS, awake)
  ~/Library/Application Support/DeskAgent/runs/*.jsonl   (read-only, never modified)
        │
        ▼
  scripts/improvement_sender.py (LaunchAgent WatchPaths throttle 60s + every 300s)
  - separate owner-only state dir (dev/ino + byte offset + durable bounded outbox)
  - strict JSONL parse, content-free v1 sanitization, HMAC-SHA256 ID remapping
  - sends only runs whose run_start has origin="user" (counts skipped_by_origin)
  - excludes improvement_self / source="improvement_loop"
  - sends over pinned SSH alias (BatchMode, StrictHostKeyChecking=yes, no shell/forwarding/TTY)
        │  (stdin JSON batch, <= 1 MiB, <= 2000 events)
        ▼
Mac mini (Linux)
  authorized_keys forced command (unique keypair per host)
  scripts/improvement_receiver.py --host bmbp --inbox-dir <inbox>
  - ignores stdin host, binds fixed --host
  - refuses any non-empty SSH_ORIGINAL_COMMAND
  - strict v1 validation + origin="user" check + atomic 0700/0600 persist + fsync BEFORE JSON ACK
  - idempotent duplicate replay (matching SHA-256 -> duplicate: true)
        │
        ▼
  deskagent.improvement.cli cycle (systemd .path on inbox/bmbp + user timer every 15m)
  - non-blocking exclusive advisory lock (cycle.lock) + persistent disable flag
  - transactional SQLite WAL store (synchronous=FULL, secure_delete=ON, 0700/0600)
  - run timing recompute (strict pairing, span union, human-wait split, unknown on missing verify)
  - recurring pattern detection (>= 3 distinct verified runs)
  - digest.md + evidence.json (max 5 issues, max 3 sanitized samples each)
  - optional isolated git worktree candidate in dedicated clone only (never touches working checkout)
```

## Exact CLI Invocations

### 1. Standalone receiver (Mac mini `authorized_keys`)

```bash
/ABS/PATH/TO/python3.12 /ABS/PATH/TO/scripts/improvement_receiver.py \
  --host bmbp \
  --inbox-dir "$HOME/.local/share/cu2-improvement/inbox"
```

Optional limits: `--max-bytes` (default `1048576`), `--max-events` (default `2000`).

### 2. Standalone sender (BMBP LaunchAgent)

```bash
/ABS/PATH/TO/python3.12 /ABS/PATH/TO/scripts/improvement_sender.py once \
  --host bmbp \
  --runs-dir "$HOME/Library/Application Support/DeskAgent/runs" \
  --state-dir "$HOME/Library/Application Support/DeskAgent/improvement-sender-state" \
  --mode ssh \
  --ssh-bin /usr/bin/ssh \
  --ssh-alias cu2-mini \
  --ssh-config "/Users/ankojh/.config/cu2-improvement/ssh_config" \
  --source-rev unknown
```

Use the app's own revision when available. Clean macOS builds (`dev_build.sh` and
`build_app.sh`, via `stamp_source_revision` in `dev_sign_lib.sh`) stamp the 12-character
Git revision in `DeskAgentSourceRevision` before signing, and `dev_install.sh` keeps it
when copying `Info.plist`. The sender reads it from `run_start`,
remembers it across scans and batches different revisions separately. Keep the
fallback `unknown` unless you know the installed app's revision. The sender and
developer checkout can each run a different version.

Other sender actions/modes:
- Status: `improvement_sender.py status --host bmbp --state-dir <dir>`
- Offline fixture mode: `--mode file --inbox-dir <inbox>`
- Retry immediately past backoff: `--force-retry`
- Compact JSON output: `--json`

### 3. Minimal off-repo standalone bundle

If deploying off-repo with plain Python 3.12 (no virtualenv), copy:

```text
<bundle>/
  scripts/improvement_receiver.py
  scripts/improvement_sender.py
  deskagent/improvement/__init__.py
  deskagent/improvement/schema.py
  deskagent/improvement/receiver.py
  deskagent/improvement/sender.py
```

Both wrapper scripts bootstrap `<bundle>` onto `sys.path` automatically (as well as
`<repo>/src` when run inside the repository).

### 4. Mini loop CLI

```bash
PYTHONPATH=src python3.12 -m deskagent.improvement.cli --state-dir "$HOME/.local/share/cu2-improvement" <command>
```

Subcommands:
- `cycle [--inbox-dir] [--digest-dir] [--db-path] [--repo-clone] [--worktrees-dir] [--min-samples 2] [--max-candidates-per-day 4] [--publish] [--gh-bin PATH] [--github-repo OWNER/REPO] [--ci-timeout-hours 3] [--release-branch release] [--eval-min-samples 10] [--cooldown-hours 24] [--baseline-rev REV] [--no-prune-inbox] [--no-edits] [--no-fetch] [--no-research]`
  - Wires `default_proposal_provider`, `run_trusted_functional_gate`, and `run_trusted_offline_benchmark` by default (pure-Python structural/control-flow verification without executing fetched repository code); iterates ranked eligible issues, skips `deduped_or_cooling`/`no_proposal`, and deduplicates identical `(base_sha, feature_flag)` patches across related findings (e.g. `launch_app` and `bring_to_front`).
- `ingest [--inbox-dir] [--no-prune-inbox]`
- `digest [--digest-dir] [--baseline-rev REV] [--print-markdown]`
- `status`
- `patterns`
- `candidates`
- `disable` / `enable`
- `mark-released --candidate-id ID --release-rev REV`
- `rollback --candidate-id ID [--feature-flag FLAG] [--reason TEXT]`
- `research [TERMS] [--offline]` (queries public arXiv Atom API with generic terms only unless `--offline`)
- `bench-cache [--iterations 200]`

## Owner-Only Data Paths & Permissions

All directories are created with mode `0700` and files with mode `0600` (symlinks refused):

| Path | Host | Purpose |
|------|------|---------|
| `~/Library/Application Support/DeskAgent/runs` | BMBP | Source RunLog JSONL (read-only input; never edited) |
| `~/Library/Application Support/DeskAgent/improvement-sender-state` | BMBP | Separate sender offsets, HMAC salt, retry state, bounded outbox |
| `~/.local/share/cu2-improvement/inbox/<host>/<batch_id>.json` | Mini | Validated incoming batches awaiting transactional ingest |
| `~/.local/share/cu2-improvement/improvement.sqlite3` | Mini | SQLite WAL store (events, summaries, buckets, health, patterns, candidates, flags) |
| `~/.local/share/cu2-improvement/digest/{digest.md,evidence.json}` | Mini | Sanitized human/agent digest outputs |
| `~/.local/share/cu2-improvement/cycle.lock` | Mini | Non-blocking exclusive advisory lock |
| `~/.local/share/cu2-improvement/DISABLED` | Mini | Persistent kill-switch sentinel (paired with `control_flags`) |
| `~/.local/share/cu2-improvement/source` | Mini | Dedicated clone for isolated candidate edits (never the operator checkout) |
| `~/.local/share/cu2-improvement/worktrees` | Mini | Temporary `git worktree` directories per candidate |

## Schema v1 & Privacy Contract

- Every event is validated against `deskagent.improvement.schema` v1 (`validate_v1_event` / `validate_v1_batch`).
- Strict JSON parsing rejects duplicate keys, NUL bytes, and `NaN`/`Infinity`.
- Content-free allowlist only: event type, pseudonymous `host`, HMAC-SHA256 remapped `run_id`/`step_id`/`file_hash`, monotonic relative timestamps, enum outcomes/states, known tool-family IDs, numeric durations/counts, and booleans.
- Forbidden content keys (prompts, messages, transcripts, screenshots, clipboard, window titles, AX text, DOM, URLs, file paths, emails, tokens, secrets) are stripped at sanitization and rejected if present in incoming batches.
- Sensitive string patterns (URLs, absolute paths, emails, bearer/API tokens, control chars) fail validation on both sender and receiver.
- Unknown tool names are rejected; unknown event types are dropped and counted under `unknown_events`.
- Self-activity (`improvement_self` or `source="improvement_loop"`) is excluded at both sender and store ingest.
- Run origin allowlist (`origin` enum: `user`, `command`, `test`): `RunLog.startRun` stamps `origin` on every `run_start` (`user` for normal panel/voice/typing/skill/instant runs, `command` for `--ask`, `test` for `DESKAGENT_DEV_HARNESS` builds, `DESKAGENT_RUN_ORIGIN=test`, or an active `test-session` support-dir expiry marker at most 4 hours ahead; split children inherit their parent's origin). The sender transmits only runs whose `run_start` declares `origin: user` (counting skips in `skipped_by_origin`, including across partial reads and backfill truncation). Both the receiver and store refuse any event whose `origin` is not `user` (counting refusals in `ingestion_health.rejected_non_user` and the digest).

## Budgets, Limits & Retention

| Control | Default |
|---------|---------|
| Batch max bytes | `1 MiB` (`1048576`) |
| Batch max events | `2000` |
| Event line max bytes | `65536` |
| Initial backfill cap | `10` files, `500` lines/file, `256 KiB`/file (EOF cursor on skipped files; `backfill_truncated` counter) |
| Incremental read cap | `4 MiB` per file per scan |
| Durable outbox cap | `128` batches / `16 MiB` (cursor held while full; `dropped_overflow` only if empty outbox cannot fit one batch) |
| Sender quarantine cap | `16` files / `2 MiB` (`0700`/`0600`, oldest evicted; `quarantined_batches` counter) |
| Raw events retention | `30` days |
| Aggregate buckets retention | `90` days |
| Candidate rate limit | `4` candidates/UTC day, `24h` cooldown per finding |
| Candidate diff limit | `<= 3` files, `<= 120` changed lines, allowlisted paths only |
| Research cache rate limit | `1` lookup per topic per `7` days (offline seeded fallback) |
| Digest cap | Top `5` issues, max `3` sanitized samples per issue |
| Sender schedule (BMBP) | `WatchPaths` (`ThrottleInterval=60s`) + every `300s` (`5m`) while awake (`ProcessType=Background`) |
| Mini loop schedule | `deskagent-improvement.path` on `inbox/bmbp` (`TriggerLimitIntervalSec=0`) + every `15m` (`OnUnitActiveSec=15min`, `Persistent=true`, `StartLimitIntervalSec=0`) |

## Multi-Host Enrollment (No Shared Keys)

1. Generate a **unique** Ed25519 keypair for the new host (e.g. `id_ed25519_cu2_ingest_<host>`).
2. Add one dedicated line in the mini's `~/.ssh/authorized_keys` with:
   - `restrict,no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc`
   - `command="... improvement_receiver.py --host <alias> --inbox-dir ..."`
3. Keep each host's sender state directory separate; store partitions batches under `inbox/<host>/` and keys events and health counters per `host`.
4. To revoke one host, delete only its line from `~/.ssh/authorized_keys`.

## Operations: Install, Status, Pause, Disable, Remove, Restore

Templates live under `packaging/improvement/`:
- `systemd/deskagent-improvement.service`, `.timer` & `.path`
- `launchd/com.deskagent.improvement.sender.plist`
- `ssh/authorized_keys.example` & `config.bmbp.example`
- `install.sh` (dry-run command reference only; installs nothing)

Common operator actions:
- Check mini loop status: `python3.12 -m deskagent.improvement.cli status`
- Check sender status: `scripts/improvement_sender.py status --host bmbp --state-dir <dir>`
- Suspend the full cycle including ingestion: `python3.12 -m deskagent.improvement.cli disable` (creates `DISABLED` sentinel and sets DB flag)
- Resume: `python3.12 -m deskagent.improvement.cli enable`
- Remove mini timer: `systemctl --user disable --now deskagent-improvement.timer`
- Remove BMBP LaunchAgent: `launchctl bootout "gui/$(id -u)/com.deskagent.improvement.sender"`
- Mark a tested branch as deployed: `python3.12 -m deskagent.improvement.cli mark-released --candidate-id <id> --release-rev <rev>`
- Mark a candidate rolled back and block future attempts for the feature: `python3.12 -m deskagent.improvement.cli rollback --candidate-id <id> --feature-flag profile_cache`
- Restore state: stop timer, restore `improvement.sqlite3` + `inbox/` from owner-only backup (`0700`/`0600`), verify `status`.

## Failure Handling

- **Mini offline / SSH failure:** sender leaves batches in durable outbox, applies exponential backoff (`15s` base, `900s` max), resumes cleanly when reachable.
- **Outbox backpressure & quarantine:** the sender scans new lines into the outbox first while there is room, then sends, alternating send and scan in turns when the outbox fills up until both finish or transport fails. Disappeared files that were not fully read (or vanished before being scanned during an upload) increment `gaps`. When the outbox is full, unread lines stay on disk with the file cursor held (no drop); `dropped_overflow` only increments if an empty outbox cannot fit a single batch. Unreadable or invalid queued batch files are moved to a private, bounded `quarantine/` directory (or unlinked if oversized/symlink), counted in `quarantined_batches`, and skipped without blocking later batches or triggering transport backoff.
- **Partial / malformed / oversized lines:** partial lines wait for `\n`; malformed or oversized lines are skipped and counted in `malformed`.
- **Log rotation / replacement / truncation / in-place rewrite / 50-file pruning:** detected via `(st_dev, st_ino)`, byte size, and a SHA-256 hash of line 1 (`run_start`) read through the same file descriptor; a changed header resets the cursor and metadata and increments `gaps`. When initial backfill skips the start of a `user` run (by lines, bytes, or file count), the sanitized `run_start` is sent once for the kept tail.
- **Duplicate replay:** matching `batch_id` + SHA-256 returns `duplicate: true`; store uses `UNIQUE(event_key)` and `MAX(...)` for monotonic sender health counters. Conflicting bytes for the same `batch_id` are refused (`batch_id_conflict`).
- **Invalid incoming batch on mini:** quarantined to `invalid_batches` table; never silently dropped.
- **Dedicated clone `git fetch` failure:** `GIT_TERMINAL_PROMPT=0` prevents hanging; ingestion and digest still complete, edits are deferred (`fetch_status="fetch_failed"`).
- **Lock contention:** `cycle.lock` (`LOCK_EX | LOCK_NB`) causes overlapping invocations to exit cleanly with `locked_out: true` and no DB/repo changes.
- **Candidate test failure / regression / no improvement:** isolated worktree is discarded; no branch commit is created.
- **Post-release regression:** `evaluate_released_candidates` compares strictly matched `deployed` live runs (`source_rev == release_rev`, matching `baseline_host`, `baseline_stage`, `baseline_flow`, `baseline_warm_class`) against recorded `baseline_live_p50_ms` (never synthetic benchmark values, no unmatched fallback), marks candidate regressed, disables feature flag, and records revert command.

## Real Cache Integration & Measured Result

`src/deskagent/learning/normalize.py` previously used an unbounded `_PROFILE_CACHE`
dict for profile bodies while `profile_name_for_family(family)` re-read and parsed
up to 4 JSON profile files (`orders`, `tools`, `desktop`, `base`) on every call,
with no capacity bound, TTL, drift invalidation, disable switch, or telemetry.

It now uses `BoundedSemanticCache` (`src/deskagent/improvement/cache.py`), configured
from `src/deskagent/improvement/cache_config.json` (`profile_cache_enabled: true`,
`profile_cache_max_entries: 64`, `profile_cache_ttl_s: 30`), keyed by
`(scope="learning_profiles", revision=<profile metadata hash>, namespace, item_id)`
with fail-closed `effect_kind="read_only"` eligibility, immediate invalidation on
drift, disable fallback, and exposed helpers (`profile_cache_stats`,
`invalidate_profile_cache`, `set_profile_cache_enabled`, `reset_profile_cache_stats`).

Measured locally on Linux (`uv run --no-sync python -m deskagent.improvement.cli bench-cache --iterations 200`, 800 `load_reviewed_profile` calls / 1600 inner lookups):

| Mode | Wall Time (ms) | Hits | Misses | Hit Rate | Work Avoided (file reads) |
|------|----------------|------|--------|----------|---------------------------|
| Disabled baseline | `2072.146` | `0` | `1600` | `0.0000` | `0` |
| Bounded cache enabled | `1168.182` | `1594` | `6` | `0.9962` | `2589` |

Speedup: **`1.77x`** on this synthetic local microbenchmark.

Next candidate optimization observed while profiling: `_profiles_revision()`
currently calls `resource_path(f"profiles/{name}.json").stat()` 4 times per lookup
(6,400 `stat()` calls per 800 `load_reviewed_profile` calls). Throttling revision
metadata checks by a short monotonic interval (while retaining explicit invalidation
hooks) should recover additional overhead.

## Research Hypotheses Tracked (Evidence-Only)

Seeded in `deskagent.improvement.research` with `evidence_only=True` and `trusted=False`:
- **EchoPath** — bounded replay/lookup caching for verified read-only state.
- **Reuse / Rewrite / Reject** — reuse only when preconditions hold; invalidate on drift.
- **GUI vs. CLI** — prefer structured CLI/API calls over slow UI actions when permitted.
- **OpenTelemetry sensitive-data guidance** — keep telemetry strictly content-free and allowlisted.

## Deterministic Source Target & Swift Telemetry Notes

- **Candidate optimization target (`mac/DeskAgent/FrontWindow.swift` `raiseForLaunch`):**
  - The launch proposal only targets `stage="action"` and `flow="launch_app"`.
    It skips a raise only if the launch response listed the chosen window as visible
    and a fresh `isInFront(target)` check succeeds. If the window appeared later,
    changed identity or is occluded, the existing raise and polling path runs.
    Standalone `bring_to_front` failures stay in the digest for investigation.
  - Verified offline via `run_trusted_functional_gate` (brace-balanced, comment/string-aware
    invariant check; zero execution of fetched code) and `run_trusted_offline_benchmark`
    (`action.launch_app.bring_calls_per_launch` static 8-case trace simulation:
    `1.0 -> 0.5`, `-50%`, `evidence_kind="branch_test"`. This measures modeled calls only).
- **Content-free scene cache telemetry (`mac/DeskAgent/{RunLog,SceneReader,PromptAgent}.swift`):**
  - `RunLog.sceneCache(outcome:reason:durationMs:workAvoided:)` emits content-free
    `event: "cache_event"`, `tool: "scene_cache"` records.
  - `SceneReader` exposes `onCacheEvent` and counters (`cacheHits`, `coalescedHits`,
    `cacheMisses`, `cacheInvalidations`), emitting on cache hits (`read_only_hit`),
    coalesced in-flight hits (`coalesced`), misses (`absent`/`expired`) with capture
    duration, and active-state invalidations (`hadState` guard, `SceneInvalidationReason.rawValue`).
  - `PromptAgent.init` wires `sceneReader.onCacheEvent` with `[weak self]`.
  - No scope, exclusion, revision, TTL (`maxAge = 1`), `maxEntries = 16`, or `budget = 0.150`
    invariants were weakened.
  - **Unverified on Linux:** `swift` / `swiftc` are not installed on this host, so macOS
    compilation, Xcode build, and live macOS runtime verification remain for the macOS
    verification step.

## Operating the installed Linux mini

The installed user service runs `bin/scheduled-cycle`. It uses a pinned interpreter,
the versioned `current` symlink and a separate clone at `source`. The example
service in Git starts in ingest-only mode until configured. The sender and
receiver install independently of the running macOS app.

```bash
base="$HOME/.local/share/cu2-improvement"
readlink "$base/current"
systemctl --user list-timers deskagent-improvement.timer
journalctl --user -u deskagent-improvement.service -n 35 --no-pager
"$base/bin/cu2" status
"$base/bin/cu2" candidates
cat "$base/digest/digest.md"
```

To pause new branches while keeping ingestion, reports, fetch and release checks
active, run `touch "$base/PAUSE_EDITS"`. Remove that marker with
`unlink "$base/PAUSE_EDITS"` to resume. To stop the entire cycle use
`"$base/bin/cu2" disable` and later `"$base/bin/cu2" enable`. The restricted SSH
receiver still accepts queued batches while the cycle is disabled. Monitor disk
space during a long interruption.

### What a candidate means

The default scheduler can add an early front-window check for a slow launch, or tune the profile cache when a compatible configuration exists.
Other findings stay in the digest for investigation. The scheduler checks
structure and compares a fixed set of modeled operations locally. It never
executes fetched code or public research. A passing candidate stays on a local
branch for review. Build and test Swift changes on macOS before shipping them.

After deploying an approved build, use the exact revision emitted by that build.

```bash
"$base/bin/cu2" mark-released --candidate-id "$id" --release-rev "$rev"
```

The database retains the offline comparison in `branch_evidence_<id>` and
starts a separate live median series. The digest waits for observations with
the selected build, host, stage, flow and warm state. A regression or manual
rollback suppresses that feature on future bases and writes the mini's local
`disabled_features.json`. This affects consumers of that file only. Reverting
a release on another host still requires the normal application release process.
When run with `--publish`, the timer advances one candidate at a time through `tested -> pushed -> merged -> released -> kept` (side exits `ci_failed`, `held`, and `regressed -> reverting -> reverted`) using non-forced fast-forward pushes only, gating merges on completed successful `Linux x86-64 CPU (X11 target)` and `macOS 14+ arm64` check runs for the exact SHA (read via `--gh-bin`, default `gh`), re-checking the real diff merge gate, advancing the `release` branch fast-forward only to the newest green `origin/main` commit, detecting installed builds by commit ancestry, and judging live regressions after `10` matching samples. `PAUSE_EDITS` and `DISABLED` stop all pushes, merges, reverts and `release` branch moves. The timer never replaces a running app directly.

## Optional Mac mini requests for code changes

The MacBook runs the app, redacts locally and sends batches over pinned SSH.
The mini's systemd timer pulls batches from its own inbox, updates SQLite, fetches
the repository and tests supported edits locally. No Traycer account or process
is needed for these steps. The MacBook does not need to accept incoming SSH.

To enable a handoff, provision the approved HTTPS webhook in the mini's
owner-only state directory as `handoff.json` (0600, never commit it).
The JSON object takes a `url` and, for header authentication, a `header`
(Authorization or X-*) and its `value`. Use the authentication method provided
for that webhook. Remove the file to turn off requests. URLs, response bodies
and credentials must stay out of logs, tickets and Git.

The mini can request review of a locally tested change, or implementation when
no built-in fix fits a repeated issue on an identified build. The latter needs
five observations and at least one second of estimated excess delay or three
failures/timeouts. Interruptions alone do not qualify. A new request requires
matching fresh observations and a successful fetch. Dirty builds, paused edits
and disabled features suppress dispatch. Use separate state with no webhook for
test data. A request contains only an event name and opaque request ID on the
wire. A private snapshot is kept in `requests/<id>.json`. The mini attempts at
most one new request per UTC day with up to three deliveries that day. It
rechecks the base and finding before retrying. A 2xx response records delivery.
The receiver must deduplicate by ID, including after a lost acknowledgement.

On receipt, validate the ID as 24 lowercase hex characters and check the local
snapshot, current day's journal, pause state, current evidence, and base SHA.
Ignore stale or completed requests. Work on a separate improvement branch,
test the change on the relevant OS, and push only that branch after passing
verification. Record the disposition in `requests/<id>.result.json`. A push
does not count as deployment. Mark a release only after the installed build
has been verified, then compare matched live measurements.

## MacBook Pro release updater (`scripts/deskagent_updater.py`)

The companion updater runs apart from any checkout under
`~/Library/Application Support/DeskAgent/updater/` via the
`com.deskagent.updater` LaunchAgent (`packaging/improvement/launchd/com.deskagent.updater.plist`):

- Fetches only `refs/heads/release` from `https://github.com/ankojh/CU2.git`
  over HTTPS with `GIT_TERMINAL_PROMPT=0` and no credentials.
- Compares `origin/release` with `DeskAgentSourceRevision` in the installed
  app's `Info.plist`. Skips when already contained; refuses unrelated or
  missing history unless the installed revision is unknown.
- Skips builds when only docs, tests, CI, or non-app files changed.
  `src/deskagent/improvement/{__init__.py,cache.py,cache_config.json}` count
  as app inputs and trigger a complete bundle (`build_app.sh`).
- Verifies `DeskAgentSourceRevision`, rejects dev-harness builds, refuses
  builds that lost `LocalSpeech` when the installed app has it, and checks
  `codesign --verify --deep --strict` plus a non-`cdhash` requirement on
  `dev_build.sh` outputs (`build_app.sh` bundles are signed and deeply
  verified by `dev_install.sh`).
- Installs via `dev_install.sh` only when idle (no active run/worker, at
  least 5 minutes since the last run, screen unlocked), or on **Update ready:
  Install Now** from the **DA** menu (which writes the empty `install-now`
  trigger file; its contents are never read as a command, path, or revision).
- Retries the same commit at most 3 times with growing waits (15m, 60m),
  uses an exclusive advisory lock (`updater.lock`), writes atomic `0600`
  `status.json`, and deletes build/stage outputs after each run.
- Install with `bash packaging/macos/install_updater.sh` and remove with
  `bash packaging/macos/remove_updater.sh`.
