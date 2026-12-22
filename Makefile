.DEFAULT_GOAL := check
PYTHON := uv run --no-sync python
PYTEST := uv run --no-sync pytest
MYPY := uv run --no-sync mypy
RUFF := uv run --no-sync ruff
BUILD_CONSTRAINTS := tests/fixtures/build-constraints.txt

.PHONY: release-evidence sync lock format-check typecheck schemas schemas-check check test contracts-test fixtures-test browser-test tools-test knowledge-test controller-test operator-test learning-test desktop-test mac-test linux-package mac-package mac-sign mac-notarize mac-dmg wheel-smoke eval-offline eval-live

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

# Ticket 14: executable offline benchmark/reporting. Requires the full guard
# suite first; offline fake-planner evidence is never live qualification.
eval-offline: sync
	@host="$$(uname -s | tr '[:upper:]' '[:lower:]')"; case "$$host" in darwin) host=macos;; linux) host=linux;; *) echo "BLOCKED: unsupported host OS $$host" >&2; exit 2;; esac; \
	os="$(OS)"; if [ -z "$$os" ]; then os="$$host"; fi; \
	if [ "$$os" != "$$host" ]; then echo "BLOCKED: OS=$$os does not match host $$host" >&2; exit 2; fi; \
	set -e; $(MAKE) --no-print-directory check; \
	$(PYTHON) -m bench.evaluate --mode offline --os "$$os" --guard-suite-passed --out reports

# Ticket 14: guarded live qualification. Explicit LIVE=1, platform and cap are
# mandatory; missing prerequisites exit BLOCKED without any provider request.
release-evidence: sync
	@host="$$(uname -s | tr '[:upper:]' '[:lower:]')"; case "$$host" in darwin) host=macos;; linux) host=linux;; *) echo "BLOCKED: unsupported host OS $$host" >&2; exit 2;; esac; \
	os="$(OS)"; if [ -z "$$os" ]; then os="$$host"; fi; \
	if [ "$$os" != "$$host" ]; then echo "BLOCKED: OS=$$os does not match host $$host" >&2; exit 2; fi; \
	$(PYTHON) scripts/collect_release_evidence.py --os "$$os" --out "build/release-evidence-$$os.json"

eval-live: sync
	@if [ "$(LIVE)" != "1" ]; then \
		echo "BLOCKED: live evaluation requires explicit LIVE=1 and OS=linux|macos" >&2; \
		echo "usage: make eval-live OS=linux LIVE=1 SPEND_CAP_USD=15" >&2; \
		exit 2; \
	fi
	@if [ "$(OS)" != "linux" ] && [ "$(OS)" != "macos" ]; then \
		echo "BLOCKED: OS must be linux or macos" >&2; exit 2; \
	fi
	@evidence=""; if [ -n "$(RELEASE_EVIDENCE_JSON)" ]; then evidence="--evidence-json $(RELEASE_EVIDENCE_JSON)"; elif [ -f "build/release-evidence-$(OS).json" ]; then evidence="--evidence-json build/release-evidence-$(OS).json"; fi; \
	$(PYTHON) -m bench.evaluate --mode live --os "$(OS)" --live --spend-cap-usd "$(or $(SPEND_CAP_USD),15)" --out reports $$evidence
