#!/usr/bin/env bash
# Provision the locked Playwright Chromium revision 1260 for DeskAgent.
# --check verifies an existing cache without network access.
# --provision performs the explicit network download through the locked
# Playwright Python package; use only when network access is authorized.
set -euo pipefail

mode="--check"
quiet=0
for arg in "$@"; do
  case "$arg" in
    --check) mode="--check" ;;
    --provision) mode="--provision" ;;
    --quiet) quiet=1 ;;
    *) printf 'BLOCKED: unsupported provisioning argument: %s\n' "$arg" >&2; exit 2 ;;
  esac
done

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python_bin="${DESKAGENT_PYTHON:-}"
if [ -z "$python_bin" ]; then
  if [ -x "$repo_root/.venv/bin/python" ]; then
    python_bin="$repo_root/.venv/bin/python"
  else
    python_bin="$(command -v python3 || true)"
  fi
fi
[ -n "$python_bin" ] || { printf 'BLOCKED: python3 is required\n' >&2; exit 2; }

if [ "$mode" = "--provision" ]; then
  if ! "$python_bin" -c 'import playwright' >/dev/null 2>&1; then
    printf 'BLOCKED: Playwright is not installed; run make sync or install the hash-locked requirements first\n' >&2
    exit 2
  fi
  # Explicit network operation requested by the operator.
  "$python_bin" -m playwright install chromium
  mode="--check"
fi

if "$python_bin" - "$quiet" <<'PY'
import importlib.metadata
import json
import os
import pathlib
import sys

quiet = sys.argv[1] == "1"
try:
    version = importlib.metadata.version("playwright")
    distribution = importlib.metadata.distribution("playwright")
    browsers_json = pathlib.Path(str(distribution.locate_file("playwright/driver/package/browsers.json")))
    data = json.loads(browsers_json.read_text(encoding="utf-8"))
    chromium = next(item for item in data["browsers"] if item["name"] == "chromium")
    revision = str(chromium["revision"])
except Exception as exc:
    if not quiet:
        print(f"BLOCKED: Playwright package/browser pin unavailable: {type(exc).__name__}")
    raise SystemExit(2)
if version != "1.66.1" or revision != "1260":
    if not quiet:
        print(f"BLOCKED: expected Playwright 1.66.1 Chromium 1260, found {version} revision {revision}")
    raise SystemExit(2)
env_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
if env_root and env_root not in ("0",):
    roots = [pathlib.Path(env_root)]
else:
    cache = pathlib.Path(os.environ.get("XDG_CACHE_HOME", pathlib.Path.home() / ".cache"))
    roots = [cache / "ms-playwright", pathlib.Path.home() / "Library" / "Caches" / "ms-playwright"]
executable_names = (
    "chrome-linux64/chrome",
    "chrome-linux/chrome",
    "Chromium.app/Contents/MacOS/Chromium",
)
found = None
for root in roots:
    for name in executable_names:
        candidate = root / f"chromium-{revision}" / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            found = candidate
            break
    if found is not None:
        break
if found is None:
    if not quiet:
        print(
            "BLOCKED: Chromium revision 1260 is not provisioned; "
            "run provision_chromium.sh --provision with explicit network access "
            "or set PLAYWRIGHT_BROWSERS_PATH to a pre-provisioned directory"
        )
    raise SystemExit(3)
if not quiet:
    print(f"Chromium revision {revision} ready: {found}")
PY
then
  exit 0
else
  exit_status=$?
  exit "$exit_status"
fi
