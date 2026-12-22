.DEFAULT_GOAL := check
PYTHON := uv run --no-sync python
PYTEST := uv run --no-sync pytest
MYPY := uv run --no-sync mypy
RUFF := uv run --no-sync ruff

.PHONY: sync lock lint format-check typecheck schemas schemas-check check test contracts-test fixtures-test

sync:
	uv sync --locked --python 3.12

lock:
	uv lock

lint: sync
	$(RUFF) check .

format-check: sync
	$(RUFF) format --check .

typecheck: sync
	$(MYPY) src tests bench

schemas: sync
	$(PYTHON) -m deskagent.contracts.export

schemas-check: sync
	$(PYTHON) -m deskagent.contracts.export --check

test: sync
	$(PYTEST) -m "not live and not desktop"

contracts-test: sync
	$(PYTEST) tests/unit/test_contracts.py -m "not live and not desktop"

fixtures-test: sync
	$(PYTEST) tests/integration/test_oracles.py -m "not live"

check: sync lint format-check typecheck schemas-check test
