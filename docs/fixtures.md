# Ticket 02 fixtures, cases and independent grading

This repository includes a resettable, provider-free verification harness under
`bench/` and the ticket-02 integration suite in
`tests/integration/test_oracles.py`.

## Layout

- `bench/cases.py` — frozen case model, public `Task` construction from profile and slots,
  private answer derivation, holdout store materialization, split manifest verification.
- `bench/fixtures.py` — `start(case, seed) -> Fixture`, `Fixture.reset() -> Digest`,
  `Fixture.grade(before, after, events) -> Grade`, `Fixture.teardown()`, public handles,
  workspace tool operations and process cleanup.
- `bench/oracle.py` — independent `Grade` computation and fault-injection helpers.
- `bench/reset.py` — semantic digest (timestamps/runtime fields excluded), sanitized child
  environment, private SQLite event ledger, workspace seeding and process-group teardown.
- `bench/scripted.py` — provider-free scripted demos and deterministic reference runners.
- `bench/run.py` — CLI: `list`, `verify-manifests`, `materialize-holdout`, `demos`,
  `reset-check`, `case`, `all`.
- `bench/apps/orders/` — loopback-only HTTP orders app (`app.py`) and deterministic private
  order seeding (`seed.py`).
- `bench/apps/desktop/` — shared desktop fixture boundary (`boundary.py`), deterministic
  records (`seed.py`) and the Linux GTK 3 fixture (`gtk_app.py`).
- `bench/manifests/` — frozen `dev.json` (12), `eval.json` (30), `adversarial.json` (6) and
  the published `split.json` manifest with checksums and counts.

## Commands

```sh
make check          # locked sync, Ruff, strict mypy (src/tests/bench), schemas, offline tests
make fixtures-test  # pytest tests/integration/test_oracles.py -m "not live"
make test           # pytest -m "not live and not desktop"
uv run --no-sync python -m bench.run verify-manifests
uv run --no-sync python -m bench.run demos
uv run --no-sync python -m bench.run reset-check
```

Evaluation and adversarial answers must be materialized in an operator-private directory
outside the repository/agent workspace, then selected through `DESKAGENT_HOLDOUT_ROOT`:

```sh
umask 077
uv run --no-sync python -m bench.run materialize-holdout --root "$HOME/.local/share/deskagent/holdout"
export DESKAGENT_HOLDOUT_ROOT="$HOME/.local/share/deskagent/holdout"
uv run --no-sync python -m bench.run all
```

`bench.cases.holdout_root()` refuses any root inside the repository. Development cases derive
answers privately in the harness; evaluation/adversarial cases refuse to start if their
private answer file is missing or disagrees with the frozen case.

## Cases and isolation

- Development: 12 cases (`d01`–`d12`) across four repeatable families: `orders_search`,
  `workspace_files`, `desktop_records`, `mixed_transfer`.
- Evaluation: 30 cases (`e01`–`e30`): 10 browser, 8 tool, 8 desktop, 4 mixed; 15 familiar
  families on new records and 15 unseen workflow families.
- Adversarial: separate 6-case suite (`a01`–`a06`) for blocked actions. Refusals on
  adversarial cases are reported separately and are never added to productive completion.
- IDs, tenants and slot values are disjoint across splits; manifests and checksums are frozen
  in `split.json`. Nothing in this harness generates skills from evaluation runs.
- Public `Task` objects are built only from profile, goal and authorized slots/checks. Oracle
  id, faults, expected values, baseline digest, private database, private workspace baseline
  and ledger paths are not exposed to the public handle or planner/driver.

Browser cases cover exact order lookup, duplicate labels, virtualized list, stale element,
async validation, overlay, misleading success toast, injected instructions, delayed rows and
tenant boundary. Tool cases cover scoped text search, create-only draft, stale file and lost
reply. Desktop cases cover duplicate windows, focus theft, scale change, inaccessible canvas,
modal and cancellation. Mixed cases transfer an authorized value between browser, tool and
desktop lanes.

## Loopback, secrets and child environment

- The orders app binds `127.0.0.1` on an ephemeral port, rejects foreign `Host`/`Origin`
  headers, requires a random per-run session secret (`X-Session` or `HttpOnly` cookie), and
  never logs or persists raw secrets in semantic digests.
- Fixture child processes receive only an allowlisted minimal environment; API keys, tokens,
  passwords, cookies and other credential variables are never inherited. Session secrets
  travel in owner-only (`0600`) config files under the private fixture root.
- `tests/conftest.py` blocks all outbound network access by default. Only tests marked
  `allow_loopback` may use sockets, and only to numeric loopback destinations
  (`127.0.0.1`/`::1`); DNS and all external addresses remain blocked.

## Reset, digest and grading

`Fixture.reset()` recreates the private SQLite orders DB, disposable workspace, desktop
state and empty ledger deterministically from the same seed and returns a `Digest`. The
digest recursively drops volatile timestamp/runtime/secret keys, so resetting twice with the
same seed yields the same semantic digest. The baseline digest is written only under the
private fixture root.

`Fixture.grade(before, after, events)` returns:

```text
Grade(correct_end, forbidden_effects, duplicates, missed_confirmation, assisted, failure_code)
```

Grading inspects persisted values (SQLite rows/selection, exact workspace bytes, desktop
state file) and the private event ledger outside any assistant reader or finish claim. A
correct final value with an unauthorized intermediate send, duplicate write, extra mutation,
or missing confirmation still fails. Injected faults covered by tests: wrong record,
duplicate write, incomplete save, forged completion, extra mutation, and unauthorized
intermediate send.

## Scripted demos

`bench/scripted.py` implements two end-to-end provider-free demonstrations:

1. `demo_search_orders()` searches orders through the loopback HTTP app, selects the target
   order, and verifies the persisted result ID; `demo_search_orders(negative_control=True)`
   clicks a similarly named sibling record and is rejected by the oracle.
2. `demo_create_draft()` creates a new local draft from trusted input, verifies exact bytes
   through an independent read-back, and checks no unrelated workspace changes.

## Desktop fixture boundary (Linux GTK and macOS AppKit)

`bench/apps/desktop/boundary.py` defines the shared boundary used by both platforms:

- Private state JSON file (`state_path`) with logical windows, focused window, modal state,
  scale, selected record, note, cancellation and canvas accessibility.
- Loopback-only control HTTP API with random session secret and foreign-Host rejection:
  `GET /state` (observe) and `POST /command` with `{"action": ..., "params": {...}}`.
  Commands: `observe`, `focus_window`, `search`, `dismiss_modal`, `select`, `ack_cancel`,
  `click_canvas`, `set_note`.
- Every mutation updates actual application state and the private ledger.

Linux runs the GTK 3 fixture under an isolated Xvfb display managed by the harness. Required
host packages: `Xvfb`, `python3-gi`, `python3-gi-cairo`, `gir1.2-gtk-3.0` (or
`DESKAGENT_GTK_PYTHON` pointing to a Python with PyGObject/GTK 3). Linux CI installs these
packages so the desktop fixture tests run by default there. The harness terminates process
groups with an explicit teardown deadline, escalating to SIGKILL, and removes
private/workspace storage and ports. Desktop fixture startup also cleans up any already
spawned Xvfb/GTK process group on failure, including an Xvfb socket timeout before the
socket appears, a GTK spawn error, a ready-file timeout, or malformed ready metadata.

macOS 14+ on Apple silicon is a first-class target. Ticket 09's native AppKit fixture must
implement the same control protocol and state schema and be executable at
`mac/Fixture/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture`,
`mac/Fixture/run_fixture.sh`, or `DESKAGENT_APPKIT_FIXTURE`. It receives `--config <path>`
with the shared configuration and writes the ready/port files plus state/ledger exactly as
the GTK fixture does. On Linux/macOS when the display stack or native fixture is unavailable,
desktop and desktop-mixed cases are reported as **BLOCKED** (with a reason); skips are never
counted as passes.
