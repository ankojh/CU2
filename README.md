# desktop-agent

Typed, versioned contracts, runtime ports and the resettable verification harness for the desktop agent (tickets 01–02).

- Python 3.12 via `uv`, Pydantic 2, jsonschema and platformdirs.
- Wire contracts live in `src/deskagent/contracts/` and are versioned `v=1`.
- JSON Schema 2020-12 artifacts are generated into `schemas/v1/`.
- Run `make check` for locked sync, Ruff, strict mypy, schema verification and offline unit tests.
- Operator notes and the contract reference are in `docs/contracts.md`; fixture, split-manifest and desktop-boundary instructions are in `docs/fixtures.md`.
- `make fixtures-test` runs the ticket 02 independent-grading suite; `bench/run.py` provides scripted demos and split checks.

No display server, model provider, credentials or user profile are touched at import time.
Optional drivers are expected to be imported lazily behind factories in later tickets.
