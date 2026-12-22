.DEFAULT_GOAL := check
PYTHON := uv run --no-sync python
PYTEST := uv run --no-sync pytest
MYPY := uv run --no-sync mypy
RUFF := uv run --no-sync ruff
BUILD_CONSTRAINTS := tests/fixtures/build-constraints.txt

.PHONY: sync lock lint format-check typecheck schemas schemas-check check test contracts-test fixtures-test browser-test tools-test knowledge-test controller-test operator-test learning-test desktop-test mac-test linux-package mac-package mac-sign mac-notarize mac-dmg wheel-smoke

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
	$(PYTEST) -m "not live and not desktop and not browser"

contracts-test: sync
	$(PYTEST) tests/unit/test_contracts.py -m "not live and not desktop"

fixtures-test: sync
	$(PYTEST) tests/integration/test_oracles.py -m "not live"

browser-test: sync
	$(PYTEST) tests/integration/test_browser.py tests/integration/test_knowledge_lanes.py -m "not live"

tools-test: sync
	$(PYTEST) tests/integration/test_tools.py -m "not live and not desktop"

knowledge-test: sync
	$(PYTEST) tests/unit/test_knowledge.py -m "not live and not desktop"

controller-test: sync
	$(PYTEST) tests/integration/test_controller.py -m "not live and not desktop"

operator-test: sync
	$(PYTEST) tests/integration/test_operator.py -m "not live and not desktop"

learning-test: sync
	$(PYTEST) tests/integration/test_learning.py -m "not live and not desktop"

linux-package: sync
	packaging/linux/build_package.sh

desktop-test: sync
	$(PYTEST) tests/desktop/test_x11.py -m "not live"

mac-test: sync
	$(PYTEST) tests/desktop/test_macos.py -m "not live"

mac-package: sync
	packaging/macos/build_app.sh

mac-sign: sync
	packaging/macos/sign_app.sh

mac-notarize: sync
	packaging/macos/notarize.sh

mac-dmg: sync
	packaging/macos/build_dmg.sh

wheel-smoke: sync
	@set -eu; \
	tmp="$$(mktemp -d)"; \
	trap 'rm -rf "$$tmp"' EXIT; \
	uv build --wheel --clear --out-dir "$$tmp/dist" --build-constraints $(BUILD_CONSTRAINTS) .; \
	uv pip install --python "$(CURDIR)/.venv/bin/python" --target "$$tmp/site" --no-deps --offline --link-mode=copy "$$tmp"/dist/deskagent-*.whl; \
	cd "$$tmp"; \
	env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u ANTHROPIC_BASE_URL \
		-u ANTHROPIC_CUSTOM_HEADERS -u ANTHROPIC_PROFILE -u ANTHROPIC_WEBHOOK_SIGNING_KEY \
		-u ANTHROPIC_IDENTITY_TOKEN -u ANTHROPIC_IDENTITY_TOKEN_FILE \
		-u ANTHROPIC_FEDERATION_RULE_ID -u ANTHROPIC_ORGANIZATION_ID \
		PYTHONPATH="$$tmp/site" "$(CURDIR)/.venv/bin/python" "$(CURDIR)/tests/integration/wheel_smoke.py" "$$tmp/site" "$(CURDIR)"

check: sync lint format-check typecheck schemas-check test
