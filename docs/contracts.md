# Desktop agent v1 contracts (ticket 01)

This repository starts the typed, versioned boundary shared by planners,
skills, drivers and tests. It performs no real I/O, makes no policy decisions
and calls no provider. Optional real drivers must be imported lazily behind
factories in later tickets; importing `deskagent.contracts` touches no display
server, credential store, model or user profile.

## Layout

- `src/deskagent/contracts/types.py` — canonical wire models, strict JSON loading, limits, time/UUID helpers.
- `src/deskagent/contracts/actions.py` — proposal schema, local intent resolution, result and error protocol.
- `src/deskagent/contracts/errors.py` — stable error vocabulary and exception hierarchy.
- `src/deskagent/contracts/ports.py` — async/sync port protocols and deterministic in-memory fakes.
- `src/deskagent/contracts/export.py` — JSON Schema 2020-12 generation and verification.
- `schemas/v1/` — generated schema artifacts (checked for zero diff by `make check`).
- `tests/fixtures/proposal_fill.json` — the passing ticket example proposal.
- `tests/{unit,integration}` — offline tests; `tests/unit/test_contracts.py` is ticket 01's named test.

## Commands

```sh
make check          # locked sync, ruff lint + format check, strict mypy, schema check, pytest -m "not live and not desktop"
make schemas        # regenerate schemas/v1 (run before committing contract changes)
make schemas-check  # regenerate in memory and fail on any missing/changed/extra schema file
make test           # pytest -m "not live and not desktop"
make contracts-test # pytest tests/unit/test_contracts.py -m "not live and not desktop"
make lint           # ruff check .
make format-check   # ruff format --check .
make typecheck      # strict mypy on src and tests
```

`live` and `desktop` pytest markers are registered; `make check` excludes both.
Use `uv run --no-sync ...` after `uv sync --locked --python 3.12`.

Python is CPython 3.12 only (`requires-python = ">=3.12,<3.13"`). Base dependencies are Pydantic 2,
jsonschema and platformdirs; development dependencies are pytest, pytest-asyncio, Hypothesis, mypy
and Ruff. `uv.lock` pins resolved versions. The CI workflow tests on Linux x86-64 CPU (Linux X11 target)
and the supported `macos-26` Apple silicon runner while keeping the macOS 14+ arm64 target;
contract tests need no display and use the fake clock.

## Wire limits and strict JSON

Every wire model subclasses `WireModel` (`strict=True`, `extra="forbid"`, `allow_inf_nan=False`).
Constants exported from `contracts.types`:

| Limit | Value |
| --- | --- |
| Protocol version | integer `1` required on `Task`, `Observation`, `Frame`, `Scope`, `Proposal` |
| Request/payload size | 65,536 UTF-8 bytes (64 KiB) |
| Individual string/key size | 4,096 UTF-8 bytes |
| JSON nesting depth | 12 containers maximum |
| Proposal steps | 1–3 for `act`; 0 for `clarify`/`finish`; 1 for `observe`/`skill` |
| Step arguments | 0–12 unique `{name, slot}` bindings |

Rejected everywhere: missing required fields (including missing explicit `null`), extra keys,
unknown versions, duplicate JSON object keys, `NaN`/`Infinity`/overflow-to-infinity, NUL
characters, over-limit strings/requests, booleans in integer positions, and non-finite floats.

Layered validation:

1. `strict_json_loads(payload)` parses `str`/`bytes` with duplicate-key, non-finite, NUL, depth,
   string-byte and 64 KiB checks, raising typed `ContractError` subclasses (`DuplicateKeyError`,
   `NonFiniteNumberError`, `NullByteError`, `DepthExceededError`, `StringTooLongError`,
   `PayloadTooLargeError`, `InvalidJsonError`, `UnknownVersionError`).
2. Pydantic `Model.model_validate(dict)` / `Model.model_validate_json(str|bytes)` enforce types,
   closed objects, required nulls, field patterns, cross-field checks and envelope limits.
   `model_validate_json` is overridden to use `strict_json_loads` first.
3. `parse_*` helpers (`parse_proposal`, `parse_task`, `parse_observation`, `parse_frame`, `parse_slot`,
   `parse_check`, `parse_verdict`, `parse_scope`, `parse_intent`, `parse_result`) combine both and
   raise `ContractError` subclasses (`InvalidProposalError` for proposals) with safe messages.
4. Context helpers (`validate_proposal_for`, `validate_step_context`, `resolve_intent`) enforce
   issued-target, authorized-slot, registered-parameter and observation-handle rules locally.

JSON Schema artifacts cannot express duplicate keys, payload byte size or depth; tests should use
both `jsonschema.Draft202012Validator` against `schemas/v1/*.json` and the Pydantic/parser APIs.

## Canonical objects

### Identifiers and time

- **UUIDv4 internal IDs** (`Uuid4Str`, canonical lowercase): `Task.id`, `Task.scope_id`, `Scope.id`,
  `Observation.run_id`, `Observation.scope_id`, `Intent.run_id`, `Intent.action_id`,
  `Intent.scope_id`, `Result.action_id`. Use `new_uuid4()`.
- **Opaque handles/refs** (`OpaqueId`): `[A-Za-z0-9][A-Za-z0-9_.-]{0,63}`, no `..`. Used for
  `Observation.id` (e.g. `o7`), `Node.ref` (e.g. `n4`), `surface`, `frame_id`, proposal
  `observation`/`target`, step arg names and slot names, registered reader/field/profile/operation
  IDs. Path literals (`/etc/passwd`, `../x`, `C:\x`), URLs, selectors (`#id`, `[x]`, `>`) and
  command-like text with spaces are rejected by this pattern.
- **Resource refs** (`ResourceRef`): `[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}`, no `..` or `://`. Used for
  `Check.subject` and `Verdict.evidence_ref`.
- **Secret refs** (`SecretRef`): opaque reference only (pattern above), never a raw secret value.
  Only `Slot(kind="secret_ref")` stores this reference.
- **RFC3339 UTC audit timestamps**: `parse_rfc3339_utc`, `format_rfc3339_utc`,
  `validate_rfc3339_utc` (require timezone-aware UTC and trailing `Z`). No audit field appears on the
  ticket-01 wire objects; later journal tickets use these helpers.
- **Monotonic nanoseconds** (`NonNegInt`): `Observation.observed_ns`, `Verdict.observed_ns`,
  `Intent.deadline_ns`, `Clock.now_ns()`, planner/driver `deadline` arguments. `Task.deadline_ms` is
  a millisecond budget; `FakeDriver.resolve` converts it to `deadline_ns = clock.now_ns() + deadline_ms * 1_000_000`.

### Task, Slot, Check, Scope

```text
Scope   = {v:1, id, account, roots:list[str], origins:list[str], windows:list[str], policy_rev:int>=0}
Task    = {v:1, id, profile, goal, scope_id, slots:dict[str,Slot], checks:list[Check], allow:list[operation_id], deadline_ms:int>=1}
Slot    = {kind:text|int|bool|resource|secret_ref, value, origin:user|trusted_read|untrusted}
Check   = {reader, subject, field, op:eq|exists|absent|contains, expected_slot:string|null}
```

- `Slot.value` must match its kind: `text` string, `int` strict integer (not bool), `bool` boolean,
  `resource` opaque `ResourceRef`, `secret_ref` opaque `SecretRef` reference only.
- `Check`: `exists`/`absent` require `expected_slot` to be explicit `null`; `eq`/`contains` require
  an `expected_slot` slot name. Only trusted readers supply evidence; never compare two values both
  sourced from a planner reply.
- `allow` entries must be unique opaque operation IDs.
- `task_allows_writes(task)` returns `len(task.checks) > 0`. A task with no trusted checks is
  verifiable only for observation/clarification: `validate_proposal_for` and `resolve_intent` reject
  `act`/`skill`/`finish` proposals and non-`inspect` steps with `TaskNotVerifiableError` (`REFUSAL`).
- `Scope` binds account, allowed roots/origins/windows and policy revision locally. No display or
  network is consulted by the contract models.

### Observation, Node, Frame, Verdict

```text
Observation = {v:1, id, run_id, lane:browser|tool|desktop, scope_id, surface, revision:int>=0,
               observed_ns, nodes:list[Node], facts:dict[str,scalar], frame_id:string|null}
Node        = {ref, role, label, enabled, visible, bounds:[x,y,w,h]|null, actions:list[str]}
Frame       = {v:1, id, encoded_width, encoded_height, crop_origin:[x,y],
               source_width, source_height, window_id, scale:number>0}
Verdict     = {state:pass|fail|unknown, check_id, evidence_ref:string|null, observed_ns}
```

- `facts` values are strict JSON scalars (`str|int|float|bool|null`), finite floats only.
- Node refs must be unique within one `Observation` revision; opaque refs are issued per revision
  and the mapping back to real targets stays in driver RAM. `bounds` is a 4-integer list or explicit
  `null`; width/height are non-negative.
- `Frame` metadata carries encoded image width/height, crop origin in the source, source
  dimensions, window identity (`WindowId`, opaque local reference) and positive scale.
- `Verdict` is returned by trusted registered readers; `evidence_ref` is an opaque ref or explicit
  `null`.

## Proposal schema (`propose` tool)

The single tool is named `propose`. All keys are required; unused nullable keys must be explicit
JSON `null`. Closed objects reject any risk/check/authorization/identity claim.

```json
{"v":1,"observation":"o7","mode":"act","message":null,"steps":[{"op":"fill","target":"n4","args":[{"name":"value","slot":"query"}],"x":null,"y":null}]}
```

This exact example ships as `tests/fixtures/proposal_fill.json`. Generated artifacts:
`schemas/v1/proposal.json` (payload schema) and `schemas/v1/propose.tool.json` (`name`, `description`,
`input_schema` wrapper for a provider tool definition). Schemas use JSON Schema 2020-12 with sorted
keys and stable ordering.

Mode rules (enforced by Pydantic locally):

| mode | steps | message | step ops |
| --- | --- | --- | --- |
| `act` | 1–3 | must be `null` | `click`, `fill`, `press`, `scroll`, `point`, `invoke` |
| `observe` | exactly 1 | must be `null` | `inspect` |
| `skill` | exactly 1 | must be `null` | `run_skill` |
| `clarify` | 0 | required non-empty question | — |
| `finish` | 0 | `null` or summary string | — |

Step shape: `{op, target, args, x, y}`.

- `target` is always a string opaque ref selecting an issued node, frame, operation, surface or
  skill. No arbitrary selector, URL or command text is accepted.
- `args` is 0–12 unique `{name, slot}` pairs resolving to authorized typed slots in `Task.slots`.
- `click`, `point`, `inspect`: zero arguments.
- `fill`: exactly one arg named `value` (text slot).
- `press`: exactly one arg named `key` (text slot resolving to `Tab`, `Escape` or `Enter`).
- `scroll`: exactly one arg named `delta` (int slot resolving to signed lines `-5..-1` or `1..5`, never 0).
- `point`: no args; `x` and `y` are required non-negative integers in the issued image's pixel grid
  (`0 <= x < frame.encoded_width`, `0 <= y < frame.encoded_height`). Raw schema/Pydantic parsing
  remains structural, but context validation, resolution and fake/driver resolution require an
  issued `Frame` object whose `id` equals the observation's non-null `frame_id`, require
  `step.target == observation.frame_id == frame.id`, and always enforce encoded pixel bounds.
  Every other op requires explicit `x: null, y: null`. Booleans are never coordinates.
- `invoke` and `run_skill` bind exactly the registered parameter names (set equality and arity)
  from the local registry.
- `Proposal.observation` must equal the current observation handle; checked by
  `validate_proposal_for`, raising `StaleObservationError` (`STALE`).

Context validation helpers in `contracts/actions.py`:

- `validate_step_context(step, observation, task, registry=None, frame=None)` — pure validation of
  scope match, issued target, registry params, slot bindings, and (for `point`) required issued
  `Frame` metadata, `step.target == observation.frame_id == frame.id` and encoded pixel bounds.
- `validate_proposal_for(proposal, observation=obs, task=task, registry=None, frame=None)` —
  observation handle check, missing-verifiable-goal refusal, then each step (passing `frame` for
  point proposals).
- `resolve_intent(step, obs, task, *, registry, epoch, action_id, deadline_ns, effect=None, before=(), after=(), frame=None)`
  — pure local resolution returning `Intent`; all authority fields are supplied/computed locally,
  never taken from the proposal. Point steps require `frame` (same identity and pixel-grid rules).
  Default effects are `inspect -> read`, `fill -> draft`, other act ops -> `commit` until ticket 03
  policy overrides them.

## Intent, Result and errors

```text
Intent = {run_id, action_id, epoch, lane, op, target, bindings:dict[str,scalar], scope_id,
          revision, before:list[Check], after:list[Check], effect:read|draft|commit|deny, deadline_ns}
Result = {action_id, status:ok|refused|unknown, code, effect:none|possible|confirmed, evidence_ref:string|null}
```

`ErrorCode` vocabulary: `OK` (success), `INVALID`, `STALE`, `AMBIGUOUS`, `BLOCKED`, `UNAVAILABLE`,
`TIMEOUT`, `INTERRUPTED`, `MISMATCH`, `UNCERTAIN`, `BUDGET`, `REFUSAL`. `Result.code` is one of
these values (non-null string). Exceptions inherit `DeskAgentError` and carry `.code`.

## Ports and fakes

Protocols in `contracts/ports.py`:

```python
class Driver(Protocol):
    async def observe(self, scope: Scope, deadline: int) -> Observation: ...
    async def resolve(self, step: Step, obs: Observation, task: Task) -> Intent: ...
    async def dispatch(self, intent: Intent, permit: Permit) -> Result: ...
    async def read(self, check: Check, deadline: int) -> Verdict: ...
    async def close(self) -> None: ...


class Planner(Protocol):
    async def decide(self, context: object, deadline: int) -> Proposal: ...


class Clock(Protocol):
    def now_ns(self) -> int: ...


class StopToken(Protocol):
    def check(self, epoch: int) -> None: ...


class Registry(Protocol):
    def get_operation(self, operation_id: str) -> RegisteredSpec | None: ...
    def get_skill(self, skill_id: str) -> RegisteredSpec | None: ...
    def get_reader(self, reader_id: str) -> RegisteredSpec | None: ...
    def has_field(self, field_id: str) -> bool: ...
```

`Permit` is an opaque placeholder (`object`) in ticket 01; ticket 03 owns the one-shot permit in
`deskagent.safety` and keeps the ticket-01 `contracts.ports.Permit` alias unchanged for wire and
fake compatibility. The safety policy, approval, redaction and watchdog operator notes are in
[docs/safety.md](safety.md).
`Clock.now_ns` and `StopToken.check` are synchronous; driver/planner methods are async.

In-memory fakes (no display, network, credentials or real time):

- `Recorder` records ordered `CallEntry(name, args)`; pass one shared recorder to multiple fakes
  to assert cross-component order (`recorder.names` or fake `.calls` / `.call_names`). Names are
  prefixed `registry.*`, `planner.*`, `driver.*`, `clock.*`, `stop.*`.
- `FakeRegistry`: `register_operation(id, params=())`, `register_skill(id, params=())`,
  `register_reader(id, fields=())`, `register_field(id)`, plus protocol read methods. Rejects
  invalid IDs/duplicate params with `ContractError`.
- `FakeClock(now_ns=0)`: `now_ns()`, `advance(delta_ns)`, `set(now_ns)`.
- `FakeStopToken(epoch=0)`: `check(epoch)` raises `StopRequested` (`INTERRUPTED`) when stopped or
  when the epoch differs; `trip()` increments epoch and latches stop; `resume(epoch)` re-arms with
  an advanced epoch.
- `FakePlanner(proposals)` / `default=...`: `decide(context, deadline)` returns the next scripted
  proposal (or raises `UnavailableError`), recording context/deadline.
- `FakeDriver(observation=..., registry=..., clock=..., stop=..., epoch=0, results=...,
  verdicts=..., default_verdict=..., effect_overrides=..., before=..., after=..., frame=...,
  recorder=...)`:
  - `observe(scope, deadline)` validates scope ID and configured frame ID, and returns the
    configured observation.
  - `resolve(step, obs, task)` is pure local resolution using the fake clock, `resolve_intent` and
    the configured `frame` (required for point steps, including target/frame identity and encoded
    pixel-grid bounds); records calls and generates a fresh UUIDv4 action ID.
  - `dispatch(intent, permit)` returns the next scripted `Result`, or a default `OK` result whose
    effect is `none` for read intents and `confirmed` for writes.
  - `read(check, deadline)` checks registered reader/field when a registry is configured, then
    returns the next scripted verdict or `default_verdict`; raises `UnavailableError` otherwise.
  - `close()` marks closed; subsequent operations raise `UnavailableError` (`UNAVAILABLE`).

Resolve and read never mutate task/observation/registry authority data; fakes only append their
own call log and scripted queues.

## Ticket 01 scope boundaries

In scope: contracts, schemas, CI, Makefile, docs, fixture and offline tests. Out of scope: real
I/O, policy decisions, provider calls, CLI entry point (`deskagent = deskagent.cli:main` arrives
with ticket 11), real drivers, app fixtures, journal or learning code.


## Ticket 02 harness boundary

Ticket 02 adds the resettable fixture harness, private independent grading, scripted demos and the shared Linux GTK / macOS AppKit desktop fixture boundary. See [docs/fixtures.md](fixtures.md) for commands, split manifest/holdout handling, loopback and credential rules, desktop requirements and blocked-platform reporting. The ticket 01 wire contracts and generated schemas are unchanged.


## Ticket 04 journal boundary

Ticket 04 adds the recovery-safe SQLite journal, budget and privacy layer under `src/deskagent/state/`; see [docs/journal.md](journal.md) for storage permissions, receipt states/read-back rules, event whitelist, exact Haiku billing, retention/purge, local export and named tests. The ticket 01 wire contracts and generated schemas are unchanged.
