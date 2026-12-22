# Ticket 10 — reviewed maps, business rules and executable skills

Ticket 10 adds the restricted local knowledge store under
`src/deskagent/knowledge/`, versioned schema exports
`schemas/v1/{map,rule,skill}.json`, reviewed builtins
`skills/builtin/orders.search/` and
`skills/builtin/workspace.create_draft/`, and the named offline test file
`tests/unit/test_knowledge.py`. No model, provider, display or credential path
can write knowledge: bundle mutations require an explicit local
`KnowledgeOperator` capability and runtime quarantine/disable uses a
scope-bound `RuntimeGuard`.

```sh
make check
uv run --no-sync pytest tests/unit/test_knowledge.py -m "not live and not desktop"
make wheel-smoke
```

## Layout and store

- `knowledge/schema.py` — strict closed models for `MapDocument` (stable
  role/name/ancestor anchors or operation anchors, allowed transitions,
  destination predicates, named fact/anchor/reader checks, capability
  fingerprint), `Rule`/`RuleFile`, `Skill`/`SkillStep`, `BundleManifest`;
  canonical compact sorted UTF-8 JSON helpers and knowledge JSON Schema 2020-12
  export. `contracts.export` lazily includes map/rule/skill schemas so
  `make schemas-check` enforces zero drift.
- `knowledge/validate.py` — strict safe-JSON parsing and semantic validation:
  no coordinates/session refs in maps; no loops/recursion/expressions/raw
  selectors/shell/network/eval/coordinates/secret literals/nesting in skills;
  at most 12 straight-line operations; typed inputs; fixed valid binds; typed
  scalar rule conditions; reviewed rule provenance (`local_operator` or
  `bundled_profile` only); rules only deny/confirm/add a registered check.
  `evaluate_rules` fails closed on expired rules, scope mismatch, unknown fact,
  non-scalar fact or type mismatch.
- `knowledge/registry.py` — immutable canonical bundles stored under the
  application data directory `knowledge/<scope_hash>/<app>/<version_digest>/`
  with `map.json`, `rules.json`, `skill.json`, `manifest.json` (owner-only
  0700 dirs/0600 regular files, symlink refusal, atomic exclusive publish).
  SQLite index `index.sqlite3` (WAL, `synchronous=FULL`, foreign keys, single
  writer, `BEGIN IMMEDIATE`) with exact tables:
  - `bundles(digest PK, scope, app, version, status, created, review_ref, prior_digest)`
  - `active(scope, app, name, digest, UNIQUE(scope, app, name))`
  Every load re-checks canonical bytes, file digests, manifest digest, DB row,
  scope hash and rule expiry; mismatch/expiry disables the version. Activation,
  rollback, disable and quarantine are transactional and race-safe. Rollback
  selects only a previously reviewed compatible digest and never re-enables
  disabled/quarantined/expired versions.
- `knowledge/match.py` — `match(task, obs)`/`KnowledgeMatcher` requires exact
  scope/account, fingerprint (profile version, origin or bundle id, account
  scope, locale, app build, required anchor set), entry screen, unique visible
  enabled anchors (missing/duplicate/renamed invalidates), typed task slots,
  destination-slot origins and current grant. Rule-authoritative facts come
  only from trusted context/provider inputs (`rule_trusted_facts`); observation
  `facts` are a separate evidence channel and never override reserved
  fingerprint fields (profile version, origin/bundle id, account scope, locale,
  app build, screen, scope hash). The reviewed orders fixture map uses the
  sentinel `$scope_origin`, resolved only for the reviewed
  `orders@orders.search@1` binding to the exact loopback `http://127.0.0.1:port`
  origin present in the active scope origins (no wildcard). Natural-language
  `offer()` caps at three descriptions; direct `require_unique()` needs a local
  `ExplicitSkillCommand` and a unique compatible match.
- `knowledge/compile.py` — `compile(bundle, task)` validates up front and yields
  one `Template` per operation. Final templates retain every original task
  check verbatim alongside skill post-checks. `SkillExecutor` re-observes and
  re-resolves live refs every step, rechecks active digest/scope/grant/rules
  and deadlines (5 s per operation or remaining task deadline), classifies via
  ticket 03, acquires approval when required and consumes a one-shot permit
  exactly once. It supports synchronous or async concrete 06/07 `resolve`,
  uses the concrete driver's `policy_surface` and returned `Intent` unchanged
  (preserving bound equality and effect), adopts the driver controller,
  authority and optional Toolkit-owned journal (never double-writing), and
  wraps driver-less fakes with its own single `DispatchGate` consumption.
  After any async approval/confirmation it rechecks rules, active digest,
  scope, grant and deadline immediately before permit consumption/dispatch.
  Postconditions and final checks require fresh verdict timestamps and exact
  `Verdict.check_id` for each check; original task checks are always verified.
  Journal acknowledgment and
  verification transitions fail closed (quarantine, unresolved receipt, no
  fallback) when durable persistence fails. Unexpected postcondition/unknown
  effect quarantines the version for that scope, preserves local and optional
  ticket-04 journal receipts, and blocks planner fallback until `reconcile()`
  receives explicit affirmative `ReconcileConfirmation` (action id + evidence
  ref) for every outstanding action, rejects truthiness/arbitrary objects, and
  verifies/writes durable terminal journal evidence before allowing fallback.
  Never dispatches after validation/precondition/tamper failure.

`scope_hash(scope)` canonicalizes the full validated `Scope` (id, account,
roots, origins, windows, policy revision), so cross-tenant/cross-account
matches and paths are isolated.

## Rules

Rules are `{id, revision, scope, source, when, require, expires_utc}`.
`when` maps trusted typed fact names to scalar equality values (strict type
match: bool is not int). `require` is `deny`, `confirm` or a registered
additional check id; widening names are rejected and a rule can only narrow a
grant. Unknown conditions/type mismatch/scope mismatch/expiry fail closed and
block writes. Learned/observed provenance is not accepted as authority;
ticket 13 may only propose rules for explicit local operator review.

## Builtins and reviewed fixtures

- `skills/builtin/orders.search/` — `map.json` uses the reviewed
  `profiles/orders.json` names: textbox `Search orders`, button `Search`,
  entry `orders.list`, search transition/destination predicate on the same
  reviewed screen with fresh result read-back, profile alias
  `orders.search@1`, scope-bound `$scope_origin` (exact loopback fixture
  `http://127.0.0.1:<port>` from the active scope through the reviewed orders
  binding), locale `en-US`.
  `skill.json` fills `filter` with input `query`, clicks `search`, and
  post-checks `search_results_match` through the new reviewed
  `orders_search_reader` (`orders:search` fields `query`/`result_ids`/
  `result_id`). The reader makes no network requests: it consumes sanitized RAM
  evidence from an actual main-frame page-driven `/api/search` response (or
  pending-token `/api/search/status` poll chain) captured for the active local
  action in the same context/tab/origin/document generation, checking exact
  request/response query and result IDs, then verifies the visible active query
  field and rendered visible result IDs in that same page. Status text or DOM
  alone cannot pass; stale evidence is invalidated before any new action or
  navigation, so repeated original task checks require no extra searches. The
  task `query` slot is used for the query and remains distinct from any
  `result_id` expected slot; `target_id` is checked when present. It never
  reads or writes persisted selection; selection remains a separate original
  task check if the task supplies one. Final task checks are never replaced.
- `skills/builtin/workspace.create_draft/` — `map.json` binds operation anchor
  `create_draft` to reviewed `workspace.create_draft` parameters
  `dest`/`body`, reader `workspace_reader` fields `exists`/`content`,
  profile alias `workspace.draft@1`, bundle id
  `deskagent.workspace.fixture`. Compilation requires an authorized user
  `dest` slot (relative scoped path), text body within 4096 bytes and not
  untrusted content; policy/toolkit enforces create-only draft directory,
  atomic link and no overwrite.
- Each builtin directory includes a synthetic `fixtures.json` (no real example
  values). Both builtins are force-included in the wheel under
  `deskagent/_resources/skills/builtin/...` and checked by `make wheel-smoke`
  from an installed wheel outside the checkout.

## Integration boundary for tickets 11 and 13

- Ticket 11 executor/controller owns run orchestration, lease/recovery and
  serialized driver calls. It should:
  1. Build `SkillRuntimeContext` from trusted state (scope, active reviewed
     profile version, locale, origin/bundle id, app build, grant/trusted facts)
     and call `KnowledgeMatcher.match/offer/require_unique` at step start; only
     an explicit trusted profile command may invoke `SkillExecutor.run`
     directly. Natural-language routing passes at most three offered
     descriptions to the single planner, and never gives a planner a
     knowledge write capability.
  2. Prefer `SkillExecutor` per compiled template (or its per-step methods) for
     skill execution; do not bypass `classify`/`authorize`/`DispatchGate`.
     Pass the controller, authority, clock, optional ticket-04 `Journal`,
     approval/confirmation providers and driver/contract registry. The executor
     already re-resolves live refs, enforces stop/epoch, scope, time, digest
     and grant checks each step, and calls `driver.observe/dispatch/read`
     through the ticket 01 `Driver` port.
  3. On `run` result `QUARANTINED`/`reconciliation_required`, do not invoke
     the planner fallback yet. Reconcile the uncertain write independently
     (for example `Toolkit.reconcile`/journal evidence) and call
     `SkillExecutor.reconcile(result, reconciler=...)`; only
     `planner_fallback_allowed=True` permits ticket 11 to fall back to the
     planner. Receipts stay preserved; operator rollback remains explicit.
  4. Surface diagnostics only via `SkillDiagnostic` (`code`, affected
     `capability`, safe `reason`, digest/step index), never raw slot values.
- Ticket 13 learning may propose `Rule` objects and candidate bundles/digests
  for explicit local operator review, but must not write the active registry
  or infer authority from demonstrations. Approval/activation uses
  `KnowledgeOperator`; promotions should use `install_bundle` (review_ref) then
  `activate`, and rollback uses `KnowledgeRegistry.rollback` after confirming
  reconciliation and compatibility. Disable/quarantine paths are already
  wired for drift/expired rules/failed verification.

## Verification notes and limitations

- Offline tests run on this Linux x86-64 host with isolated temporary
  directories, deterministic clocks and fake drivers; `make check` excludes
  `live`, `desktop` and `browser`.
- `make wheel-smoke` builds and installs the wheel outside the checkout,
  verifies bundled builtins/profiles/schema resources and makes no provider
  calls.
- macOS 14+ Apple silicon is a first-class target; this knowledge package is
  pure Python/POSIX and its tests pass on this Linux host, but native macOS
  execution of this ticket is BLOCKED/not run here (no macOS host). No test
  skip is counted as a pass.
