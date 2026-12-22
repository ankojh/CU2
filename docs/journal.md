# Ticket 04 — recovery journal, measured spend and privacy

Ticket 04 adds the recoverable evidence layer under `src/deskagent/state/`.
Importing `deskagent.state` opens no database, credential store, display,
watchdog or network connection; journals, keychains and databases are created
only by explicit constructors. Tests use isolated temporary stores and an
in-memory `FakeKeychain` backend; no user credentials, ambient desktop or live
provider service are touched.

## Layout and commands

- `src/deskagent/state/db.py` — application data directory via `platformdirs`,
  owner-only permissions (`0700` directory, `0600` files; owner-only Windows ACL
  via `icacls`), symlink refusal, SQLite WAL/`synchronous=FULL`/
  `foreign_keys=ON`/`busy_timeout=1000`, single-writer `BEGIN IMMEDIATE`
  transactions and typed storage errors.
- `src/deskagent/state/migrations.py` — forward migrations inside one
  transaction using `PRAGMA user_version`; a failing migration rolls back both
  schema and version.
- `src/deskagent/state/receipts.py` — `Journal`, receipt state machine, keyed
  request digests, in-process keychain adapters/backends, sanctioned
  evidence/event validation, recovery, retention purge and local-only aggregate
  export.
- `src/deskagent/state/budget.py` — exact `Decimal` Haiku 5.5 rates, usage
  normalization/idempotency, worst-case unknown usage, reservations and caps.
- `src/deskagent/state/metrics.py` — strict event field whitelist, independent
  monotonic stage timings, provider TTFT vs executable-plan timing and process
  privacy defaults (disable SDK debug logging and core dumps where supported).
- `tests/integration/test_crash_recovery.py` — this ticket's named offline
  integration test (real subprocess crash, concurrent CAS, disk-full refusal,
  billing boundary, duplicate usage, secret-free WAL/export, retention).

```sh
make check
uv run --no-sync pytest tests/integration/test_crash_recovery.py -m "not live and not desktop"
```

For desktop tests from the repository root, source `../.build-tools/desktop-env`
first; ticket 04's journal tests are offline and need no display.

## Storage contract

`Journal(data_dir=..., keychain=..., allowed_roots=..., utc_now=..., mono_ns=...)`
creates/verifies a private state directory (default:
`platformdirs.user_data_dir("deskagent", appauthor=False, roaming=False)`).
Existing state paths are refused if they are symlinks, non-regular files, not
owned by the current user, or have any permissions other than exact `0700`
(dirs) / `0600` (files, including `-wal`, `-shm`, `-journal` sidecars). The
state directory and private `tmp/` subdirectory must not be inside any
supplied `allowed_roots` workspace root. SQLite temporary storage is
`temp_store=MEMORY`; `secure_delete=ON`; all other writes use
`BEGIN IMMEDIATE` with the single-writer lock, so concurrency either commits
cleanly or fails closed (`JournalBusyError`/`StateConflictError`). Disk-full
and I/O failures roll back and raise `DiskFullError`/`StorageError`; callers
must not dispatch when persisting `ISSUING` raises.

Tables (schema v1 via `PRAGMA user_version`):

- `runs(id PK, scope_hash, profile, policy_rev, state, epoch, started_utc, ended_utc, terminal_code)`
- `actions(id PK, run_id FK, seq, op, lane, target_ref, request_digest, external_key, state, check_ref, started_ns, ended_ns, UNIQUE(run_id, seq))`
- `events(run_id FK, seq, kind, offset_ns, fields_json, PRIMARY KEY(run_id, seq))`
- `usage(run_id FK, request_id PK, model, effort, fresh, cache_write_5m, cache_read, output, cost_micro_usd, rate_rev, estimated)`

Only opaque local references and a keyed HMAC-SHA256 request digest are stored;
raw bindings/arguments/prompts/secrets never enter the database, WAL or logs.
`runs.scope_hash` hashes the opaque scope UUID for scope queries. `actions.request_digest`
HMACs canonical request material (`scope_id`, `lane`, `op`, `target`, `bindings`,
`revision`, `before`, `after`, `effect`; local `action_id`/`run_id`/`epoch`/
deadline excluded so equivalent requests compare across runs). The key is
loaded/created under `JOURNAL_DIGEST_KEY_NAME` in the injected keychain
(`FakeKeychain` in tests; `SystemKeychain` lazily uses an in-process macOS
`Security.framework` backend with `SecItemCopyMatching` and create-only
`SecItemAdd` via ctypes — no secret in argv/environment/logs — or Linux
`secret-tool` with key material only on stdin; an explicit `KeychainBackend`
may be injected). Only item-not-found triggers key creation: transient read
errors, locks or duplicate-item races raise/fail closed, never overwrite an
existing key and never fall back to plaintext. If no key can be read/stored,
`request_digest` is `NULL`, `journal.key_available`/`journal.cross_run_comparison`
are `False`, and same-run conflicting unresolved targets are still refused; no
unkeyed digest or key on disk is substituted.

## Receipts and recovery state machine

```python
journal = Journal(data_dir=dir, keychain=FakeKeychain(), mono_ns=clock.now_ns)
receipt = journal.begin(intent, profile="base", policy_rev=1)
# Before any external dispatch, transactionally persist ISSUING:
journal.advance(receipt.id, "PREPARED", "ISSUING")
# ... perform the single external call (never replay it) ...
journal.advance(receipt.id, "ISSUING", "ACK", {"code": "OK", "effect": "confirmed"})
# Terminal states require independent read-back evidence:
journal.advance(
    receipt.id,
    "ACK",
    "VERIFIED",
    {
        "read_back": True,
        "evidence_ref": "ev-1",
        "outcome": "verified",
    },
)
```

- `begin(intent)` creates a `PREPARED` receipt (`actions.id = intent.action_id`,
  monotonic `started_ns`, `seq` unique per run, run row created if absent).
  Re-calling with the same action id/request returns the existing receipt.
  Optional `profile`/`policy_rev` populate the run row (defaults `"unknown"`,
  `0`). `external_key` is persisted only with `deduplicate=True` (documented
  deduplication); duplicate key + same request returns the existing receipt,
  differing request material fails closed. Without `deduplicate=True` an
  external key is refused (`UnsupportedIdempotencyKey`).
- `advance(id, expected, next, evidence=None)` is compare-and-swap in one
  transaction: actual state must equal `expected`, transition must be allowed,
  `UPDATE ... WHERE id=? AND state=?` must touch exactly one row, and a
  sanitized `action_transition` event is written atomically. Concurrent or
  stale writers get `StateConflictError`; no conflicting write proceeds.
- States: `PREPARED -> ISSUING` (never dispatch before this commits),
  `PREPARED -> FAILED` (abandonment), `ISSUING -> ACK | UNCERTAIN | BLOCKED`
  (and `VERIFIED | FAILED` only with read-back), `ACK/UNCERTAIN ->
  VERIFIED | FAILED | BLOCKED`, `BLOCKED -> VERIFIED | FAILED` only with
  explicit operator review. `VERIFIED`/`FAILED` are terminal.
- Independent read-back is mandatory before `VERIFIED`/`FAILED` from
  `ISSUING`, `ACK` or `UNCERTAIN`: evidence must include `read_back: True`
  (aliases `independent_read_back`/`independent`) and an opaque
  `evidence_ref`/`check_ref`. Transport failure alone never proves absence and
  raises `IndependentReadBackRequired`. If the target cannot be recovered
  without sensitive payloads, advance to `BLOCKED` (reason
  `sensitive_payload_required`, `unrecoverable_without_sensitive_payload`,
  `manual_reconciliation_required` or `blocked`). `BLOCKED` requires
  `{"operator_review": True, "evidence_ref": "..."}` to resolve or fails with
  `ManualReconciliationRequired`.
- Evidence is a strict allowlist (`evidence_ref`, `check_ref`, booleans
  `read_back`/`independent_read_back`/`independent`/`operator_review`/
  `operator_resolved`, enum `reason`, `code`, `effect`, `outcome`/`status`).
  Unknown keys, raw text, non-allowlisted enums and secret-like references are
  rejected (`InvalidEvidenceError`); nothing raw is persisted.
- `unresolved(scope)` returns receipts in `ISSUING`, `ACK`, `UNCERTAIN` or
  `BLOCKED` for the scope (string scope id or `Scope` model), ordered by run
  insertion and sequence, not wall-clock time. A conflicting new `begin` in
  the same run with the same `target_ref`, request digest or external key
  raises `ConflictingUnresolvedWrite` until the old receipt is resolved.
- `recover(scope)` / `abandon_prepared(scope)` on restart abandons only
  `PREPARED` rows to `FAILED` with reason `abandoned_on_restart`; `ISSUING`,
  `ACK`, `UNCERTAIN` and `BLOCKED` are left untouched for independent
  read-back/manual reconciliation. There is no automatic replay or inferred
  completion/absence anywhere in the journal.

The schema keeps `usage` rows tied to runs; `record_usage` auto-creates an
unscoped run only when a caller records usage without `begin` and supplies no
`scope_id`, and `emit` similarly auto-creates an unscoped run if needed.

## Events, timings and metrics

`emit(kind, fields, *, run_id=None, offset_ns=None)` writes one sanitized
event. The active run set by `begin` (or a `run_id` in `fields`/argument)
identifies the row; `offset_ns` is a monotonic nanosecond reading supplied or
taken from the journal's monotonic clock. `kind` must be in `EVENT_KINDS`
(`capture`, `encode`, `queue`, `provider_start`, `provider_first_byte`,
`provider_complete_proposal`, `provider_plan_ready`, `guard`, `dispatch`,
`settle`, `verify`, `action_transition`, `usage_recorded`,
`invariant_failure`, `reservation`, `run_start`, `run_end`,
`reconciliation_reviewed`, `purge`, `provider_failed`,
`provider_interrupted`, `stage`). Fields are restricted to non-negative
integer counts/timings (`INT_FIELDS`), booleans (`BOOL_FIELDS`), closed enums
(`ENUM_FIELDS`) and opaque IDs (`OPAQUE_FIELDS`). Unknown kinds/fields, raw
text, non-allowlisted enum values and secret-like strings are rejected before
SQLite sees them (`EventValidationError`), so WAL and event exports stay free
of raw prompts/bindings/secrets.

`metrics.TimingRecorder(mono_ns=..., journal=..., run_id=...)` measures each
stage independently with a monotonic clock:

```python
recorder = TimingRecorder(mono_ns=clock.now_ns, journal=journal, run_id=intent.run_id)
with recorder.measure(Stage.CAPTURE) as timing:
    ...
# timing.duration_ns and recorder.timings()/total_ns()/by_stage() available
```

`Stage` covers `capture`, `encode`, `queue`, `provider_start`,
`provider_first_byte`, `provider_complete_proposal`, `provider_plan_ready`,
`guard`, `dispatch`, `settle` and `verify`; `record(stage, started_ns=...,
ended_ns=..., action_id=...)` records explicit ordered monotonic marks and
emits the stage event when a journal/run is attached. `ProviderTiming(start_ns,
first_byte_ns, complete_proposal_ns, executable_plan_ns)` reports
`client_ttft_ns` (first byte), `proposal_complete_elapsed_ns`,
`time_to_executable_plan_ns` and `plan_build_ns` separately; marks must be
non-negative and monotonic. UTC `started_utc`/`ended_utc`/cutoffs are RFC3339
UTC only and are not used for durations or ordering; a backwards wall clock
does not change receipt sequence, monotonic timings or unresolved ordering.

`Journal(data_dir, privacy_hardening=True)` calls `apply_privacy_defaults()`,
which raises known provider/HTTP SDK loggers to `WARNING`
(`disable_sdk_debug_logging()`) and sets `RLIMIT_CORE` to `(0, 0)` on POSIX
(`disable_core_dumps()`; returns `False` where unsupported). Both helpers are
also exported for callers that do not open a journal.

## Billing, usage and budget

Rates are Haiku 5.5 standard USD per million tokens, documented from
[Claude Haiku 5.5 rate source](https://platform.claude.com/docs/en/models/haiku-5-5/overview)
(`RATE_SOURCE_URL`, revision `RATE_REV = "haiku-5-5-standard-2026-12"`):

| Counter | USD / million tokens | Micro-USD per token |
| --- | --- | --- |
| fresh input (`fresh`) | 0.10 | 0.10 |
| five-minute cache write (`cache_write_5m`) | 0.125 | 0.125 |
| cache hit (`cache_read`) | 0.01 | 0.01 |
| output (`output`) | 0.50 | 0.50 |

`compute_cost(fresh, cache_write_5m, cache_read, output)` uses disjoint
provider counters: `total_prompt = fresh + cache_write_5m + cache_read`, never
adding cached tokens twice. At total prompt ≤ 100,000 the rates above apply;
above 100,000 (boundary `100,001`) all four rates get the fivefold multiplier
and `CostBreakdown.invariant_failure` is `True` (stored `rate_rev` becomes
`LONG_CONTEXT_RATE_REV = RATE_REV + "+long-context-5x"` and an
`invariant_failure` event with reason `long_context_multiplier` is emitted).
Amounts are accumulated exactly in `Decimal` microdollars and rounded once per
request with `ROUND_HALF_UP`: 1,000 fresh + 2,000 hit + 120 output = 100 + 20 +
60 = **180 microdollars**.

`journal.record_usage(usage)` accepts `Usage`, `UsageRecord` or a mapping with
`run_id`, `request_id`, `model`, `effort`, token counters (`fresh`,
`cache_write_5m`, `cache_read`, `output`), optional `estimated`,
`upper_bound_micro_usd`/`cost_micro_usd` and `rate_rev`. Supplying
`cost_micro_usd` for known counters must match the exact Decimal result or is
rejected. Rows include retries, failed calls (zero/known counters) and
interrupted responses (unknown counters or estimated flag) as separate
`request_id`s. Duplicate `request_id` with identical values is idempotent (no
new row/cost); duplicate missing-token reports stay idempotent even when the
remaining budget changed (an explicit differing bound still conflicts);
conflicting values raise `UsageConflictError`. Unknown usage (`None` counters)
is stored `estimated=1` with worst-case cost = explicit upper bound, else the
matching active reservation bound (`request_id` match or sole unlabelled
reservation), else the currently unreserved remaining task budget; a fully
reserved interrupted request therefore records its reservation bound rather
than $0. Unknown usage is reported separately in
`BudgetSnapshot.estimated_micro_usd` and export
`estimated_count`/`estimated_cost_micro_usd`. `record_usage` or
`reconcile_usage(request_id, actual)` reconciles an estimated row to exact
counters once (releasing any matching reservation and restoring the exact
confirmed/estimated split across restart); later reconciliation conflicts.
`list_usage(run_id=None)` and `get_usage(request_id)` read back sanitized rows.

Default caps per task/run (`BudgetCaps`): **$0.25 = 250,000 microdollars**,
**60 provider requests**, **150 primitives**, **180 s = 180,000,000,000 ns
active time**. `journal.reserve(run, upper_bound, requests=..., primitives=...,
active_ns=..., request_id=...)` (also `journal.budget.reserve`) accepts an int
microdollar upper bound, `UpperBound` or mapping and atomically checks cost +
estimated + reserved against every cap; a request exceeding any remaining cap
raises `BudgetExceeded` (code `BUDGET`) without mutating counters. A matching
reservation is settled when usage is recorded (`request_id` match, or the sole
unlabelled active reservation), otherwise `journal.budget.release(...)`
releases it. `BudgetTracker.record_activity(run, primitives=..., active_ns=...)`
also enforces primitive/active-time caps. Usage recorded beyond caps is kept
and flagged in `BudgetSnapshot.invariant_failures` rather than silently lost;
`BudgetTracker.snapshot(run)` reports confirmed, estimated, reserved amounts
and remaining requests/primitives/active time. Reopening a journal restores
usage totals into the budget tracker.

## Retention, purge and local export

`journal.purge(scope, *, now=None, review_unresolved=False)` uses UTC cutoffs:
sanitized events are kept **7 days**, receipts (resolved actions, their runs
and cascaded usage) **30 days**. If unresolved receipts exist in the scope,
purge fails closed with `UnresolvedReviewRequired` (listing receipt ids) unless
`review_unresolved=True` or a callback receives the unresolved tuple and
returns `True`; even then unresolved receipts (and their runs) are preserved
until resolved. Purge deletes in one transaction, reports counts in
`PurgeReport`, and best-effort checkpoints WAL. `now` accepts an aware UTC
datetime or RFC3339 UTC string (tests use a fixed clock).

`journal.export_aggregates(scope)` (alias `export_sanitized`) is local-only
(`local_only: True`) and returns only sanitized aggregates: run/action state,
op, lane and terminal-code counts, unresolved count, event kind counts and
stage duration totals, usage confirmed/estimated counts and cost/token totals,
long-context invariant-failure count, retention policy and version. It contains
no action ids, refs, digests, external keys, bindings, raw fields or secrets.

## Verification and known limits

- Ticket tests use isolated temporary directories, `FakeKeychain`, fake UTC
  and monotonic clocks, and real subprocess kills. `make check` runs offline
  lint/format/type/schema/unit tests; the named integration test is also run
  explicitly.
- Linux (Debian x86-64) is verified on this host. macOS 14+ arm64 is the
  first-class supported target and is exercised by CI, but native macOS
  Security.framework keychain calls (exercised offline via the injectable
  `MacOSKeychainBackend` fake API) and AppKit checks are **BLOCKED/NOT RUN** on
  this Linux host; Windows owner-only ACL code is implemented behind a platform
  guard and is also **BLOCKED/NOT RUN** here. Never count a skip as a pass.
- SQLite WAL durability and subprocess kill recovery are verified locally;
  power-loss/faulty-filesystem behavior beyond SQLite FULL synchronous mode is
  not simulated. Unknown-usage reservations without a caller upper bound
  conservatively consume currently unreserved task budget until reconciled.
