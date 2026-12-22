# desktop-agent

Typed, versioned contracts, runtime ports, resettable verification harness, the safety boundary and the recovery journal for the desktop agent (tickets 01–04).

- Python 3.12 via `uv`, Pydantic 2, jsonschema and platformdirs.
- Wire contracts live in `src/deskagent/contracts/` and are versioned `v=1`.
- JSON Schema 2020-12 artifacts are generated into `schemas/v1/`.
- Ticket 03 local safety lives in `src/deskagent/safety/` with `profiles/base.json`; operator notes are in `docs/safety.md` and named tests are `tests/unit/test_safety.py`.
- Run `make check` for locked sync, Ruff, strict mypy, schema verification and offline unit tests.
- Operator notes and the contract reference are in `docs/contracts.md`; fixture, split-manifest and desktop-boundary instructions are in `docs/fixtures.md`.
- `make fixtures-test` runs the ticket 02 independent-grading suite; `bench/run.py` provides scripted demos and split checks.
- Ticket 04 recovery journal, budget, metrics and privacy live in `src/deskagent/state/`; operator notes, rate source and named test command are in `docs/journal.md` and named tests are `tests/integration/test_crash_recovery.py`.
- Ticket 05 cached Haiku planner lives in `src/deskagent/planner/` with static instructions in `prompts/v1.txt`; operator notes, resource packaging, live-test opt-in and the blocked live-verification note are in `docs/planner.md`, with named tests `tests/unit/test_planner.py` and `tests/live/test_haiku.py`. Built wheels bundle `prompts/v1.txt` and `profiles/base.json` under `deskagent/_resources/`; run `make wheel-smoke` to verify an installed wheel outside the checkout.
- Ticket 06 scoped Chromium control lives in `src/deskagent/drivers/browser/` with packaged `profiles/orders.json`; operator notes, sandbox/network containment, permit/stop and independent read-back details are in `docs/browser.md`, with real-Chromium tests in `tests/integration/test_browser.py` run via `make browser-test` (locked Playwright 1.66.1 and matching Chromium 1260; `make check` stays offline). Built wheels also bundle `profiles/orders.json` under `deskagent/_resources/`.
- Ticket 07 typed local operations and restricted MCP adapter live in `src/deskagent/drivers/tools/` with packaged `profiles/tools.json`; operator notes, disabled production manifest, isolated demo and verification details are in `docs/tools.md`, with `make tools-test` and `tests/integration/test_tools.py`. Built wheels bundle `profiles/tools.json`; `make wheel-smoke` verifies it.
- Ticket 08 desktop adapter (shared platform probe contract, Linux X11 implementation, pinned Cua Driver MCP wrapper, scoped handles, exact frames and XI2 watcher) lives in `src/deskagent/drivers/desktop/` with packaged `profiles/desktop.json`; operator notes, pinned release/digests, MCP schema manifest, guards, frame transform and isolated-session instructions are in `docs/desktop.md`, with `make desktop-test` and `tests/desktop/test_x11.py`. Built wheels bundle `profiles/desktop.json`; `make wheel-smoke` verifies the pinned manifest and profile outside the checkout.
- Ticket 09 native macOS AppKit host, release packaging scripts and gated tests live in `mac/DeskAgent.xcodeproj`, `mac/DeskAgent/*.swift`, `mac/Fixture/`, `packaging/macos/`, and `src/deskagent/drivers/desktop/macos.py`; operator notes, pinned arm64 Cua Driver release/digests, permissions/Retina/APFS details, blocked Mac/signing/live checks and integration points are in `docs/macos.md`, with `make mac-test` and `tests/desktop/test_macos.py`.
- Ticket 10 reviewed maps, rules and executable skills live in `src/deskagent/knowledge/`, `schemas/v1/{map,rule,skill}.json` and `skills/builtin/{orders.search,workspace.create_draft}/`; operator notes, store integrity/rollback/quarantine behavior, reviewed builtins and the integration boundary for tickets 11/13 are in `docs/knowledge.md`, with named tests `tests/unit/test_knowledge.py` and bundled wheel checks in `make wheel-smoke`.

No display server, model provider, credentials or user profile are touched at import time.
Optional drivers and watchdogs are imported/created lazily behind explicit factories or constructors.
