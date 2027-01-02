#!/usr/bin/env bash
# Install the standalone DeskAgent updater and its LaunchAgent.
# Copies scripts/deskagent_updater.py into the updater directory apart from any
# Git checkout, writes optional bundle-input settings, renders the LaunchAgent
# plist, and loads it with launchctl (unless --dry-run is passed).
set -euo pipefail

fail() {
  printf 'install_updater.sh: %s\n' "$*" >&2
  exit 1
}

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
template="$repo_root/packaging/improvement/launchd/com.deskagent.updater.plist"
source_script="$repo_root/scripts/deskagent_updater.py"

python_bin=""
python_root=""
browsers_dir=""
home_dir="$HOME"
app_path=""
support_dir=""
state_dir=""
plist_dir=""
dry_run=0

while [ $# -gt 0 ]; do
  case "$1" in
    --python) python_bin="${2:-}"; shift 2 ;;
    --python-root) python_root="${2:-}"; shift 2 ;;
    --playwright-browsers) browsers_dir="${2:-}"; shift 2 ;;
    --home) home_dir="${2:-}"; shift 2 ;;
    --app-path) app_path="${2:-}"; shift 2 ;;
    --support-dir) support_dir="${2:-}"; shift 2 ;;
    --state-dir) state_dir="${2:-}"; shift 2 ;;
    --plist-dir) plist_dir="${2:-}"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    -h|--help)
      printf 'Usage: %s [--python PATH] [--python-root DIR] [--playwright-browsers DIR] [--dry-run]\n' "$0"
      exit 0
      ;;
    *) fail "unknown argument: $1" ;;
  esac
done

support_dir="${support_dir:-$home_dir/Library/Application Support/DeskAgent}"
state_dir="${state_dir:-$support_dir/updater}"
app_path="${app_path:-$home_dir/Applications/DeskAgent.app}"
plist_dir="${plist_dir:-$home_dir/Library/LaunchAgents}"
log_dir="$home_dir/Library/Logs"
plist_out="$plist_dir/com.deskagent.updater.plist"
installed_script="$state_dir/bin/deskagent_updater.py"
request_file="$state_dir/install-now"

[ -f "$template" ] || fail "missing plist template: $template"
[ -f "$source_script" ] || fail "missing updater script: $source_script"

if [ -z "$python_bin" ]; then
  for candidate in \
    /opt/homebrew/bin/python3.12 \
    /usr/local/bin/python3.12 \
    "$(command -v python3.12 2>/dev/null || true)" \
    "$(command -v python3 2>/dev/null || true)"; do
    if [ -n "$candidate" ] && [ -x "$candidate" ]; then
      if "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' 2>/dev/null; then
        python_bin="$candidate"
        break
      fi
    fi
  done
fi
[ -n "$python_bin" ] && [ -x "$python_bin" ] || fail "Python 3.12+ not found (pass --python PATH)"
"$python_bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 12) else 1)' \
  || fail "$python_bin must be Python 3.12 or newer"

[ ! -L "$state_dir" ] || fail "refusing symlink state dir: $state_dir"
mkdir -p -m 0700 "$state_dir" "$state_dir/bin"
chmod 0700 "$state_dir" "$state_dir/bin"
mkdir -p "$plist_dir" "$log_dir"

install -m 0700 "$source_script" "$installed_script"

# Persist optional bundle-build input paths (never URLs or commands).
"$python_bin" - "$state_dir/settings.json" "$python_root" "$browsers_dir" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
py_root, browsers = sys.argv[2].strip(), sys.argv[3].strip()
existing = {}
if path.is_file() and not path.is_symlink():
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            for k in ("python_root", "playwright_browsers"):
                v = loaded.get(k)
                if isinstance(v, str) and v.strip():
                    existing[k] = v.strip()
    except (OSError, ValueError):
        pass
if py_root:
    existing["python_root"] = py_root
if browsers:
    existing["playwright_browsers"] = browsers
if existing:
    fd, tmp_name = tempfile.mkstemp(prefix=".settings.", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (json.dumps(existing, indent=2, sort_keys=True) + "\n").encode("utf-8"))
        os.close(fd)
        fd = -1
        os.replace(tmp_name, path)
    finally:
        if fd >= 0:
            os.close(fd)
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
PY

# Write an initial status.json so the DA menu knows the updater is installed.
if [ ! -e "$state_dir/status.json" ]; then
  "$python_bin" - "$state_dir/status.json" "$app_path" <<'PY'
import json
import os
import plistlib
import re
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

status_path = Path(sys.argv[1])
app_path = Path(sys.argv[2])
installed = None
plist_path = app_path / "Contents" / "Info.plist"
if plist_path.is_file() and not plist_path.is_symlink():
    try:
        info = plistlib.loads(plist_path.read_bytes())
        raw = info.get("DeskAgentSourceRevision") if isinstance(info, dict) else None
        if isinstance(raw, str):
            cleaned = raw.strip().lower()
            if re.match(r"^[0-9a-f]{7,40}$", cleaned):
                installed = cleaned[:12]
    except Exception:
        pass
now = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
payload = {
    "v": 1,
    "state": "checking",
    "installed": installed,
    "available": None,
    "build_kind": None,
    "last_error": None,
    "reason": None,
    "attempts": 0,
    "next_retry_at": None,
    "last_checked_at": None,
    "last_updated_at": now,
    "last_installed_at": None,
}
fd, tmp_name = tempfile.mkstemp(prefix=".status.", dir=str(status_path.parent))
try:
    os.fchmod(fd, 0o600)
    os.write(fd, (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    os.close(fd)
    fd = -1
    os.replace(tmp_name, status_path)
finally:
    if fd >= 0:
        os.close(fd)
    if os.path.exists(tmp_name):
        os.unlink(tmp_name)
PY
fi

# Render LaunchAgent plist with XML-escaped substitutions.
"$python_bin" - "$template" "$plist_out" \
  "$python_bin" "$installed_script" "$state_dir" "$app_path" "$support_dir" \
  "$request_file" "$log_dir/deskagent-updater.out.log" "$log_dir/deskagent-updater.err.log" <<'PY'
import html
import os
import sys
import tempfile
from pathlib import Path

template = Path(sys.argv[1]).read_text(encoding="utf-8")
out_path = Path(sys.argv[2])
values = {
    "__PYTHON__": sys.argv[3],
    "__UPDATER_SCRIPT__": sys.argv[4],
    "__STATE_DIR__": sys.argv[5],
    "__APP_PATH__": sys.argv[6],
    "__SUPPORT_DIR__": sys.argv[7],
    "__REQUEST_FILE__": sys.argv[8],
    "__OUT_LOG__": sys.argv[9],
    "__ERR_LOG__": sys.argv[10],
}
rendered = template
for key, val in values.items():
    rendered = rendered.replace(key, html.escape(val, quote=True))
fd, tmp_name = tempfile.mkstemp(prefix=".updater-plist.", dir=str(out_path.parent))
try:
    os.fchmod(fd, 0o644)
    os.write(fd, rendered.encode("utf-8"))
    os.close(fd)
    fd = -1
    os.replace(tmp_name, out_path)
finally:
    if fd >= 0:
        os.close(fd)
    if os.path.exists(tmp_name):
        os.unlink(tmp_name)
PY

if [ "$dry_run" -eq 1 ]; then
  printf 'Dry-run complete: wrote %s and %s (launchctl skipped)\n' "$installed_script" "$plist_out"
  exit 0
fi

if [ "$(uname -s)" != "Darwin" ]; then
  fail "launchctl is only available on macOS (use --dry-run on Linux)"
fi

uid="$(id -u)"
launchctl bootout "gui/$uid/com.deskagent.updater" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$uid" "$plist_out"
printf 'Installed updater LaunchAgent: %s\n' "$plist_out"
