# Ticket 05 — cached Haiku planner with bounded reasoning

Ticket 05 adds the direct Anthropic Messages planner under
`src/deskagent/planner/` with the static prompt in `prompts/v1.txt`. Importing
`deskagent.planner` reads no credentials, creates no provider client, opens no
socket and touches no display, watchdog or user profile. A client, keychain
lookup and network connection are created only by an explicit
`AnthropicPlanner.start()` / decision call.

## Layout and commands

- `src/deskagent/planner/anthropic_client.py` — locked official SDK client
  (`AsyncAnthropic`, `max_retries=0`), credential resolution, standard endpoint
  enforcement, streaming request execution, bounded retry/repair, stop hooks,
  timing and event/usage recording, and the async `Planner` port implementation.
- `src/deskagent/planner/prompt.py` — static prompt loader, provider-compatible
  strict schema derived from ticket 01, strict-schema local setup verification,
  stable tools+system prefix fingerprint, request/count parameter builders and
  conservative input-cap estimation.
- `src/deskagent/planner/context.py` — `PlannerContext`, safe task/check/slot/
  receipt/focus/failure/provenance summaries, trusted/untrusted user content
  blocks, unrelated-sibling trimming and local proposal validation.
- `src/deskagent/planner/usage.py` — disjoint provider counter mapping, exact
  actual cache creation/hit reading, diagnostic miss reporting, attempted-call
  usage rows, worst-case reservations and cache diagnostics via ticket 04.
- `src/deskagent/resources.py` — safe resource resolution for canonical
  source-checkout files and installed-wheel bundled package data
  (`deskagent/_resources/...`); used by both the prompt loader and ticket-03
  policy profile loader.
- `prompts/v1.txt` — canonical static system instructions (one block ending in
  `cache_control: {"type": "ephemeral", "ttl": "5m"}`).
- `profiles/base.json` — canonical reviewed base policy profile.
- `tests/fixtures/provider_propose_tool.json` — stable generated strict tool
  definition fixture owned by this ticket.
- `tests/unit/test_planner.py` — ticket 05 named offline unit/integration tests
  (including real official SDK with mock HTTP transport and fake SSE).
- `tests/live/test_haiku.py` — opt-in live provider tests and latency report
  (excluded from `make check`; require explicit credentials).
- `tests/integration/wheel_smoke.py` — out-of-checkout built-wheel smoke check
  for bundled prompt, tool schema and policy resources with no credentials.

```sh
make check
uv run --no-sync pytest tests/unit/test_planner.py -m "not live and not desktop"
make wheel-smoke
# Explicit live verification only (not available in this environment):
DESKAGENT_LIVE_ANTHROPIC=1 ANTHROPIC_API_KEY=... \
  uv run --no-sync pytest tests/live/test_haiku.py -m live -s
```

## Bundled runtime resources and wheel smoke

The canonical prompt (`prompts/v1.txt`) and policy profile
(`profiles/base.json`) stay at the repository root. Hatch `force-include`
maps those exact canonical files into every built wheel as
`deskagent/_resources/prompts/v1.txt` and
`deskagent/_resources/profiles/base.json`.

`deskagent.resources.resource_path()` resolves resources explicitly and safely:

- In a source checkout (detected by the exact module path plus
  `src/deskagent/resources.py` and `pyproject.toml` markers) it resolves the
  canonical root file.
- In an installed wheel it uses `importlib.resources` under
  `deskagent/_resources`, rejects missing files, rejects traversal/absolute/
  backslash/NUL names and verifies the resolved path stays inside the bundled
  package data directory. `SYSTEM_PROMPT_PATH` and `default_profile_path()`
  use this resolver, so an installed client never walks arbitrary parent
  directories or reads unrelated files.

`make wheel-smoke` builds a wheel with the locked backend constraints in
`tests/fixtures/build-constraints.txt` (hatchling 1.33.0 and its pinned build
dependencies), installs it into a temporary target outside the checkout, runs
`tests/integration/wheel_smoke.py` from a temporary working directory with all
provider credential/override environment variables removed, and loads the
bundled prompt, strict tool schema and policy profile. It asserts module and
resource paths come from the installed wheel (not the checkout) and that
bundled bytes match the canonical sources.

## SDK, credentials, endpoint and children

- `pyproject.toml` / `uv.lock` pin the official Python SDK
  (`anthropic==1.17.0`, with its locked `httpx2` transport dependency).
- `AsyncAnthropic` is instantiated with `max_retries=0`, the fixed standard
  base URL `https://api.anthropic.com`, no constructor base-URL/endpoint
  override, `open_telemetry=False`, and `trust_env=False` on the persistent
  HTTP client. `ANTHROPIC_BASE_URL` and ambient `ANTHROPIC_CUSTOM_HEADERS` /
  beta-style header overrides are ignored/cleared. Requests use no beta flags,
  sampling controls (`temperature`, `top_p`, `top_k`) or assistant prefill.
- API key resolution: local credential store first (`API_KEY_NAME =
  "deskagent.anthropic.api_key.v1"` in the ticket-04 `Keychain`/
  `SystemKeychain` interface), else `ANTHROPIC_API_KEY` for development.
  Test injection uses `FakeKeychain` or an explicit `env` mapping without
  touching OS credentials. Keys are never logged, persisted, embedded in
  errors or included in provider prompts/count requests.
- `child_env_without_secrets()` returns a copy of an environment with all
  `ANTHROPIC_*` variables, key/token/secret/password/credential-like names
  and supplied secret values stripped; use it for every child process. The
  planner itself spawns no child process.
- SDK debug logging is disabled with ticket-04 `disable_sdk_debug_logging()`
  at startup; journals also apply ticket-04 privacy defaults when constructed
  with `privacy_hardening=True`.

## Request shape and strict schema

Each decision is a fresh one-turn request:

- `model: "claude-haiku-5-5"` (fixed; no model routing/switching).
- `max_tokens`: `1024` at low effort, `2048` at medium effort.
- `thinking: {"type": "adaptive"}`; `output_config.effort`: `"low"` or
  `"medium"`; `tool_choice: {"type": "auto"}`; streaming via
  `client.messages.stream(...)`; the final assembled message is obtained with
  `get_final_message()` only after a complete SSE stream ending in
  `message_stop`.
- `system`: exactly one static text block ending in
  `cache_control: {"type": "ephemeral", "ttl": "5m"}`. The prompt text is read
  from `prompts/v1.txt` (~1.2k words, naturally above the 512-token cache
  minimum; no padding).
- `tools`: exactly one custom client tool, stable order and exact bytes:
  `name="propose"`, `description="Return one bounded proposal. The controller
  checks and executes it."`, `strict=true`, and a closed provider schema
  derived from the ticket-01 `Proposal` model. Derivation removes provider
  unsupported keywords (`$schema`, numeric bounds) and converts the lookaround
  `..` patterns to simple regexes; local Pydantic + cross-field validation
  remains authoritative for types, extras, duplicate keys, NUL/size/depth,
  `..`/`://` and all semantic rules. `verify_provider_schema()` runs as a
  local setup smoke check in the constructor/startup and the generated fixture
  lives in `tests/fixtures/provider_propose_tool.json`.
- No native computer toolset or arbitrary code/browser tools are present;
  custom steps share the same authority/observation contract across lanes.

## Context, caching and egress privacy

`PlannerContext` requires the local `Task`, original `Observation` (retained
locally for validation only) and a ticket-03 `SafeObservation` produced by
`redact(obs, scope, ...)`. Nothing else is serialized to the provider.

User content is one fresh user turn with:

1. One labeled **trusted** JSON block: task id/profile/masked goal/scope/
   deadline, check summaries, safe slot summaries (secret refs and tainted
   untrusted-origin slots carry no value; trusted text values are masked/
   truncated), allowed operation IDs, skill IDs,
   last three sanitized receipt summaries, focus ref, sanitized previous
   failure, verdict summaries, observation provenance and optional sanitized
   repair error code.
2. One explicitly labeled **untrusted** JSON block containing only the redacted
   `SafeObservation` fields with the base64 image removed.
3. At most one masked image block (`SafeImage` from ticket 03) after the
   untrusted observation text.

No raw driver descriptions, hidden nodes, unmasked pixels, raw bindings,
secrets or raw error text are accepted or serialized. Local proposal
validation also rejects targets absent from the safe observation (including
guessed refs of dropped sensitive nodes), stale observation IDs, unknown
refs and invalid slot/registration bindings.

The static tools+system prefix is byte-stable; dynamic screen/task content is
after the cache breakpoint. At startup the fixed prefix is counted with the
official token-count endpoint (a static placeholder user message only, never
dynamic or unredacted content). If that count endpoint is unavailable, the
fallback is the full conservative UTF-8 byte length of the canonical
tools+system prefix plus the envelope margin (never bytes/3); this pushes the
pre-send estimate near/over the cap so an official count must succeed for the
redacted request before any message request is sent, otherwise the planner
fails closed (`UNAVAILABLE`) with zero message requests. The pre-send bound is
`fixed_prefix_tokens + dynamic_text_utf8_bytes + 4,784 visual-token reserve +
1,024 envelope margin`, capped at **16,384 input tokens including
tools/images**. When the bound is near the cap (`>= 14,336`), unrelated
observation sibling nodes (not focus, previous-failure target or
check-referenced nodes) are trimmed while preserving checks, focus, previous
failure and provenance, and the official token-count endpoint is called on
the redacted request before sending; any remaining count above 16,384 is
rejected with `PlannerInputOverflowError` and no message request is sent.

## Effort, repair and outcomes

- Routine decisions use low effort / `max_tokens=1024`.
- Medium effort / `max_tokens=2048` is used for initial cross-app planning
  (`cross_app_initial=True`), a controller-supplied repair trigger
  (`ambiguous_evidence`, `failed_verification`, `truncation`) or the single
  fresh internal repair. `verified_checkpoint=True` returns to low effort.
- A complete stream is accepted only when `stop_reason == "tool_use"` and
  there is exactly one `tool_use` block named `propose` whose input passes the
  closed schema and local context validation. Prose and hidden thinking blocks
  are ignored and never displayed.
- Multiple tool blocks, wrong tool name, text-only replies, `max_tokens`,
  `schema_enforcement_failed`, invalid schema/reference/binding fail without
  side effects. The first such failure triggers one fresh medium request with
  a sanitized allowlisted `previous_attempt_error` code and no prior assistant
  blocks/tool results; a second failure raises `PlannerPausedError`
  (`pause=True`, `reason_code`). Refusal is terminal (`PlannerRefusalError`)
  and never repaired/retried. Stale observation, mismatch and non-verifiable
  task errors are terminal local contract errors.
- No partially received tool input is ever parsed as an action; the stream
  must end with `message_stop` and the final assembled message is parsed.
- `PlannerOutcome` returns the validated `Proposal` plus effort, max tokens,
  repair flag, attempts, request IDs, final usage record, monotonic timing
  (client TTFT first SSE event, proposal complete, executable plan) and cache
  diagnostic. `decide()` returns only the `Proposal` for the ticket-01 port.

## Transport, retries, cancellation and usage

- Persistent AsyncClient (warm keep-alive connection) with connect timeout
  2 s, stream idle timeout 5 s, absolute request timeout 12 s (low) / 25 s
  (medium), capped by remaining monotonic task deadline. One in-flight request
  per run is enforced process-wide (`PlannerBusyError` for concurrent calls).
- At most one retry per logical request for connect failures, 429, 529 and
  transient 5xx (500/502/503/504) before a complete decision. Delay is full
  jitter `0–400 ms` or `Retry-After` when it fits remaining task time; if it
  does not fit there is no retry. Auth/permission (401/403), other 4xx,
  refusal, mid-stream disconnect/truncation and cancellation are never
  retried.
- Before each network attempt the planner reserves a worst-case upper bound
  through ticket 04 (`journal.reserve`): capped 16,384 prompt tokens at the
  highest input rate (5m cache write 0.125 USD/Mtok) plus full output
  allowance (`2,560` micro-USD low / `3,072` micro-USD medium), one provider
  request. Exceeding remaining budget raises `PlannerBudgetError` with no
  request. SDK retries are disabled (`max_retries=0`), so multiplication
  cannot happen.
- Every attempt records a separate ticket-04 usage row with actual fresh /
  5m-cache-write / cache-read / output counters and exact Decimal cost when
  available, including retries and refused/truncated responses. Definitive
  pre-response failures (connect failure, HTTP error status) record known
  zero-token failed calls (zero cost, one request counted); partial/disconnected,
  timed-out or cancelled streams record unknown usage estimated at the
  reserved upper bound (`estimated=True`, reported separately until
  reconciled). Provider request ID (from response headers when available,
  otherwise the local attempt ID) is logged in provider events and, when safe
  and unique, used as the usage request ID.
- Sanitized ticket-04 events record `provider_start`, `provider_first_byte`,
  `provider_complete_proposal` (actual cache counters and `cache` enum
  `hit`/`write`/`miss`; diagnostic miss whenever `cache_read == 0`),
  `provider_plan_ready`, `provider_interrupted`, `provider_failed`, and
  `usage_recorded`. `provider_interrupted` and estimated usage count
  interrupted/cancelled requests.
- Stop integration: pass a `StopController` (or use one as the stop token).
  The stop hook cancels the active stream task and closes the provider
  transport; epoch is checked before send, on every SSE event, after the final
  message, after validation and before returning. A late response cannot
  revive an old epoch and yields no proposal/side effect. External
  cancellation and stop both count an interrupted request when sent.
- `aclose()` closes the transport and unregisters the stop hook.

## Cache diagnostics and live verification

Usage/cache counters are read from the actual final assembled message
(including the five-minute `cache_creation` detail when the flat cache-creation
counter is absent). The `CacheDiagnostic` records `hit` when
`cache_read_input_tokens > 0`, `write` when only cache creation occurred, and
`miss` when no cache read occurred; a diagnostic miss flag is true whenever
`cache_read_input_tokens == 0`;
cache write/hit amounts are stored disjointly in ticket-04 usage rows and
exact cost is computed there.

Live verification (`tests/live/test_haiku.py`) is **BLOCKED / NOT RUN** in the
current environment: no test credentials are embedded and no network/provider
calls were made. The live tests are opt-in via `DESKAGENT_LIVE_ANTHROPIC=1`
plus `ANTHROPIC_API_KEY` (or local credential store), and cover the two benign
identical-prefix fixture calls (valid proposal, billed usage, cache
hit/diagnostic miss) and a latency report with two independent warm 20-request
series: one carrying text plus a synthetic maskable screenshot and one
text-only. Each series reports its own p50/p95 executable-plan time and cache
counts, with cold schema setup/first-request latency reported separately. A
missing credential or opt-in reports BLOCKED/skipped, never a pass.

## Verification and known limits

Verified on Debian 12 x86-64 (`Linux macmini 6.12.122+deb13-amd64`,
CPython 3.12.16, `anthropic==1.17.0`, `httpx2==2.18.1`):

- `make check` — Ruff lint/format, strict mypy, schema zero-diff check and
  offline pytest all pass: **638 passed, 87 deselected** (ticket-05 offline
  tests included: 94 in `tests/unit/test_planner.py`).
- `uv run --no-sync pytest tests/unit/test_planner.py -m "not live and not desktop"`
  — **94 passed** using the real official SDK with `httpx2.MockTransport` and
  fake SSE streams; no network, loopback or paid calls. Regressions cover the
  full-byte startup count fallback (requires official count before send and
  fails closed when uncertain), interrupted medium stream provider-ID
  reservation release with 3,072 micro-USD estimated cost, and resource
  resolution/traversal rejection.
- `make wheel-smoke` — **passed**: built a wheel with the locked build backend
  constraints, installed it into a temporary directory outside the checkout
  and loaded the bundled prompt, strict tool schema and base policy with no
  credentials or network; module/resource paths came from the temporary
  installed wheel and matched the canonical source bytes.
- `uv run --no-sync pytest tests/live/test_haiku.py -m live -q` — **2 skipped,
  BLOCKED**: opt-in and credentials absent; skips are not counted as passes.
  With `DESKAGENT_LIVE_ANTHROPIC=1` and no usable credential both tests also
  skip with the BLOCKED credential message. No live network call was made and
  no latency p50/p95 or provider cache hit was measured live.
- Apple silicon macOS 14+ is a first-class release target and runs the same
  offline suite in CI, but native macOS runtime checks are not executed on this
  Linux host and are reported BLOCKED/NOT RUN. Provider live latency/cache
  billing checks are BLOCKED/NOT RUN without explicit credentials.
- The planner never executes actions, never stores raw conversations/prompts
  or secrets, and retains task/observation data only locally in RAM.
