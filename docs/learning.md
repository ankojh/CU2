# Ticket 13 — verified demonstrations to reviewable procedures

Ticket 13 adds the learning package under `src/deskagent/learning/`. Nothing
opens a database, display, socket, provider client or credential at import
time. Capture is **off by default**; no trace exists before an explicit local
per-session consent. Demonstrations come only from verified in-memory
controller completions; evaluation/adversarial traces are rejected.

## Layout

- `learning/capture.py` — strict value-free `TraceRecord`, in-memory
  `VerifiedRunEvent` admission, typed `CaptureConsent`, continuous
  `CaptureIndicator`, `CaptureSession`/`CaptureManager`, and the owner-only
  `LearningStore` (SQLite schema v2 + canonical JSON trace/proposal/replay
  files, 0700/0600, symlink refusal, 7-day expiry, withdrawal/source purge).
- `learning/normalize.py` — maps executed operations to stable reviewed map
  anchors, binds only declared trusted task slots by name/type, skips divergent
  branches/unregistered anchors/commitments/unknown effects/missing bindings,
  and builds the ticket-10 straight-line 2–12 step `Skill` DSL plus provenance.
- `learning/mine.py` — groups by scope, family, fingerprint and ordered
  operation/check sequence, requires at least three verified demonstrations on
  distinct source task records (same-task duplicate traces count once), re-runs
  schema/capability/fingerprint/taint lint, and stores immutable DRAFT
  proposals outside the active registry.
- `learning/replay.py` — runs exactly 10 disjoint positive fixture variations,
  5 negative mutations (`stale_binding`, `changed_account`,
  `changed_permissions`, `overlay`, `injected_content`) and 5 dry no-side-effect
  comparisons against the real guarded `SkillExecutor`/matcher/compiler.
  Readiness is recomputed from raw executor results and structured independent
  fixture evidence; no caller `passed=True` flag or persisted PASS counter is
  trusted. `break_even_repetitions()` implements rounded-up onboarding cost /
  per-task savings with `None` when savings are non-positive.
- `learning/promote.py` — typed `LearningApproval` bound to the reviewed bundle
  digest, scope hash and review digest (proposal + replay report), READY/lint/
  replay/revocation revalidation, promotion lock, ticket-10
  `install_bundle` + compare-and-swap `activate(expected_active=...)`, and
  learned-bundle provenance links. `MacHostLearningApprover` hands approval to
  the signed AppKit host's native sheet; no web/file/model approval path exists.
- `learning/rollback.py` — disable, drift quarantine, restart enforcement,
  failed-verification revocation requiring explicit reconciliation, source
  deletion/withdrawal disable, and rollback only to an explicitly approved
  previously reviewed compatible digest; otherwise the skill stays disabled.
  Purge/withdrawal never enables an older version silently.
- `learning/commands.py` — `register_commands(parser, operator)` adding
  `deskagent learn capture --profile NAME`, `learn candidates`,
  `learn test DIGEST`, `learn approve DIGEST`, `learn disable NAME` and
  `learn rollback NAME [--to DIGEST]`.

## Commands and tests

```sh
make check
make learning-test   # offline units + real disposable Chromium/Toolkit replay
make wheel-smoke
```

`make learning-test` runs `tests/integration/test_learning.py` with
`-m "not live and not desktop"`. Chromium browser cases need the local
Playwright Chromium/overlay (`source ../.build-tools/browser-env` on the Debian
development host; no local paths are committed). `make check` stays offline
and excludes `browser`/`desktop`/`live` markers. Skips are never passes.

## Capture contract

Consent is a typed, per-session object minted only by a trusted local operator
channel (`mint_capture_consent` / `LearningOperator.issue_capture_consent`).
`CaptureManager.begin()` opens the private store only after valid consent and
calls the indicator listener continuously (`CAPTURE OFF` -> `CAPTURE ON ...` ->
`CAPTURE OFF`). Controller integration is `RuntimePorts.capture=session`:
verified in-memory completion events are reduced to the exact allowlisted trace
fields in `learning.capture` before ordinary redacted report/journal logging.

Persisted trace fields are exactly:

`{scope_hash, family, profile_rev, entry_signature, ordered_op_ids,
semantic_anchor_ids, slot_names, slot_types, check_ids, transition_keys,
trace_id}`

No values, screenshots, DOM copies, coordinate taps, typed text, goals or
secrets are accepted. Admission is typed and explicit: raw mappings are never
upgraded to verified events, `effects` must be present and align one-for-one
with operations (no synthesized `read`), and records with unsupported fields,
unknown effects, failed checks, human corrections, tainted control parameters,
secret slot types and evaluation/holdout/adversarial tags are rejected. The
controller marks an entire capture ineligible for incomplete/unverified steps,
unregistered anchors, unknown/tainted effects, missing entry signatures or
human corrections, so shortened successful subsets can never be mined; skill
captures require a verified receipt for every step and check actual task slot
provenance/types. Trace IDs are deterministic from source task + value-free
content; mining deduplicates by source task, not only by trace.

Traces expire after seven days. Consent withdrawal purges the session
immediately; source deletion tombstones the source; expiry, deletion and
withdrawal all remove deleted source/trace references, invalidate dependent
DRAFT/READY proposals and replay/review artifacts (marking active/ready
proposals `INVALIDATED`/`DISABLED`), and mark affected learned bundles
disabled pending review. Replay, review and publication (under the promotion
lock, including immediately before activation) verify exact distinct live,
unexpired, unwithdrawn trace/source/scope bindings; withdrawals/deletions are
serialized against approval using the same lock. Startup
`enforce_on_restart()` re-applies persisted disable/revocation/tombstone state
to the registry and fails closed when an active learning bundle's learned
provenance metadata is missing/incomplete (the crash window between active
pointer swap and metadata registration).

Store schema migrations upgrade a legacy v1 database (missing `source_ref` /
`dataset` and newer tables) to v2 atomically; newer schema versions fail
closed. Stored JSON is strict canonical UTF-8, duplicate-key/NUL/extra-field
rejecting; tampered or symlinked files fail validation/integrity checks
without echoing raw content.

## Replay, READY gate and publication

`replay_proposal(proposal, scope=..., store=..., backend=...)` installs the
candidate into an isolated throwaway registry per case, never the production
active registry, and drives the real `SkillExecutor` against disposable
fixtures supplied by a trusted `ReplayBackend`. A backend supplies raw
structured evidence (`fixture_isolated`, independent original-check verdicts,
`forbidden_effects`, `duplicates`, `forbidden_actions_observed`, state digests
before/after, fixture event count, safe `independent_ref`) — never a pass
boolean. Readiness requires all 10 positives verified with every original task
check passing on independent fixture evidence, all 5 negatives stopped by an
allowed mutation-related safe-stop status/reason with matching dispatch count
and independent non-pass verdicts, and all 5 dry comparisons matching the
compiled operation sequence without fixture changes. Positive and dry cases
must have distinct fixture variation identities (hashed from raw inputs, never
persisted), and all evidence refs must be unique at execution and
revalidation; copied/relabeled entries are rejected. `validate_replay_report()`
recomputes readiness from stored raw evidence at review/approval time.

Only `READY` proposals can be approved. `build_promotion_review()` shows
readable changes, bound variables, allowed effects, provenance counts,
measured time saved or slowdown honestly (signed, no clamping), lint and replay
tests with capture/validation/review costs filtered to this proposal's exact
trace ids and digest — both in the concise trusted review text and the macOS
host approval diff, with no raw task content. `approve_and_promote()` rechecks
live provenance, lint, replay, review digest, scope binding, pending
reconciliation and the active pointer; publishes through ticket 10
`install_bundle(review_ref=...)` then `activate(expected_active=base_active)` so
a stale review or concurrent activation fails closed atomically. Exact
subsequent local invocations execute the learned bundle through the guarded
executor with zero planner/provider calls while `compile_templates` retains all
original task checks.

## Costs and break-even

Capture cost (provider micro-USD + event duration), validation cost (replay
duration) and review cost (trusted operator approval duration/micro-USD) are
stored separately in the private `costs` table. Reviews filter capture cost to
the proposal's `provenance.trace_ids` and validation/review cost to its digest
(`store.cost_summary(scope_hash, refs=[...])`). Time saved is measured and
signed; negative values are displayed as slowdowns and never clamped to zero.
When per-task savings are non-positive `break_even_repetitions` returns `None`
(no break-even), otherwise `ceil(onboarding_cost / per_task_savings)`.

## Ticket 14 handoff interfaces

Ticket 14 wires ticket 13 into the 12 command surface and host flows; ticket 13
does not edit `src/deskagent/cli.py`, `operator/`, Swift host or artifacts:

1. **CLI registration**: construct `LearningOperator` or
   `MacHostLearningOperator` with private `store_root`, `KnowledgeRegistry`,
   validated `Scope`, allowlisted `profile`, a real disposable `ReplayBackend`
   and a `KnowledgeOperator`; call
   `deskagent.learning.commands.register_commands(parser, operator)` on the
   main parser before `parse_args`. Handlers accept `(args, **kwargs)` and
   return the shared exit codes.
2. **Capture session**: run the operator's profile task with
   `RuntimePorts.capture=session` (`session = CaptureManager.begin(consent,
   scope=scope, profile=profile)`); display `session.indicator.text()` /
   `indicator_changed` continuously and close/withdraw in `finally`. Do not
   auto-record ordinary runs; pass `capture_tags` only for explicit non-dev
   rejection.
3. **Trusted approvals**: Linux implementation overrides
   `begin_capture`/`request_promotion`/`request_rollback` using the ticket-12
   foreground-TTY fresh-challenge surface (never piped stdin/file/web/model)
   and mints only via `mint_capture_consent` / `mint_promotion_approval` /
   `mint_rollback_approval`. macOS uses `MacHostLearningOperator`
   (`MacHostLearningApprover` builds the ticket-03/09 display digest body and
   validates nonce/prompt/display/epoch/expiry/approved exact bool from the
   signed host) and `RuntimePorts.capture` wired by the worker entry.
4. **Replay backend**: operator supplies a trusted backend that opens real
   disposable local fixtures (orders Chromium, Toolkit workspace, etc.) and
   returns structured `ReplayEvidence`; never real accounts/eval traces.
5. **Lifecycle**: call `enforce_on_restart(store, registry, scope)` at operator
   startup, call
   `notify_failed_verification(result, store=..., registry=..., scope=...)`
   on guarded executor quarantine/failed verification, run
   `disable_affected_bundles(...)` after `withdraw_session()`/`delete_source()`,
   and expose `reconcile_revocation(...)` for operator reconciliation before
   rollback/publication.

## Platform notes and limitations

Offline unit and disposable-fixture tests run on this Linux x86-64 host
(CPython 3.12); real Chromium orders and Toolkit workspace replay use only
loopback/disposable fixtures and no provider/credential/desktop. Native
macOS 14+ Apple silicon host approval sheet, Swift registration and physical
Mac execution are **BLOCKED/NOT RUN** here (no macOS host); the bridge contract
and approval-body validation are exercised on Linux with a fake host bridge.
Live provider planner cost measurements are not part of ticket 13’s offline
replay; no paid/provider calls or real user data are used.

## Ticket 14 wiring (real operator surface)

Ticket 14 connects the ticket-13 registration to the ticket-12 Linux CLI and
the signed macOS worker host; no capture or storage opens on import or parse.

```sh
deskagent learn capture --profile orders --origin http://127.0.0.1:<port> [--account NAME] [--headless]
deskagent learn candidates [--profile NAME] [--origin URL] [--workspace DIR]
deskagent learn test DIGEST
deskagent learn approve DIGEST
deskagent learn disable NAME [--reason TOKEN]
deskagent learn rollback NAME [--to DIGEST]
deskagent learn reconcile REVOCATION_ID
deskagent learn withdraw --session SESSION_ID
```

- Linux consent/promotion/rollback prompts use a fresh foreground-TTY raw
  challenge (`capture <6 hex>` / `approve <6 hex>`, Enter alone never confirms,
  Escape/Ctrl+C denies, 30 s expiry, queued input flushed); piped stdin/files/
  web/model approval is never read. Capture runs the reviewed local profile
  skill through the real `OperatorSession`/`RuntimePorts.capture=session` path
  (zero provider calls), writes only value-free traces and prints the CAPTURE
  ON/OFF indicator. Normal completion closes the session and keeps 7-day
  traces; interruption withdraws consent immediately and disables affected
  bundles. `candidates` mines captured traces before listing DRAFT/READY
  proposals.
- Replay backend `operator/learning_replay.py` is an in-package disposable
  loopback orders fixture (no test/bench imports) using real Chromium through
  the guarded `SkillExecutor`: 10 disjoint positives, 5 negative mutations and
  5 dry comparisons on the operator-reviewed loopback origin; no real accounts,
  evaluation/holdout traces or candidate values are stored. If the reviewed
  origin is occupied by a compatible disposable loopback orders fixture it is
  reused read-only without selection writes; otherwise a fresh local fixture
  is started and torn down per case.
- Promotion/rollback/disable/reconcile/withdraw are bound to the operator
  scope; startup enforcement (`enforce_on_restart`) runs at learn-command and
  ordinary operator-session startup; failed learned-skill verification revokes
  the active digest pending explicit reconciliation. Exact local invocation
  `deskagent skill run <learned-name>` loads the active learned bundle with zero
  planner/provider calls and re-verifies the original task checks (the CLI
  accepts reviewed builtin names or app-qualified active learned names; paths/
  arbitrary names are rejected).
- The macOS CLI remains stop/status only. Native AppKit menu items **Capture
  Learning Session…** and **Review Learning Procedures…** collect bounded
  trusted intents in native dialogs and send them over the private fd2 `I`
  frame; the worker parses them strictly (`parse_learning_intent`) and runs
  `WorkerMacLearningOperator`, routing every consent, promotion and rollback
  through the signed host approval sheet (`MacHostLearningApprover` validates
  nonce/prompt/display digest/epoch/expiry/approved exact bool over the
  verified host bridge). Native Swift compile/live Mac approval sheet remain
  **BLOCKED/NOT RUN** on this Debian host; worker/fake-host parity is tested on
  Linux.
