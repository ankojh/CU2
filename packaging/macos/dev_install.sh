#!/usr/bin/env bash
# Install a freshly built DeskAgent into the applications folder:
#   - refuse while a prompt or worker is running (stale state after a crash is ignored)
#   - keep a timestamped backup of the replaced app (newest 3)
#   - sign the staged app with the local identity and verify it deeply
#   - swap it in, start it, and restore the backup automatically if it fails to start
# With no app installed yet, the built app itself is installed (without the
# bundled Python that the older Advanced session needs; see build_app.sh).
# A complete bundle from build_app.sh (DESKAGENT_BUILD_APP=build/macos/DeskAgent.app)
# replaces the whole app, bundled Python included.
# For testing against a throwaway app, override DESKAGENT_APP_DEST,
# DESKAGENT_BUILD_APP, DESKAGENT_SUPPORT_DIR, DESKAGENT_STAGE_DIR and
# DESKAGENT_BACKUP_DIR. Never run tests against ~/Applications/DeskAgent.app.
set -euo pipefail

fail() {
  printf 'dev_install.sh: %s\n' "$*" >&2
  exit 1
}

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# shellcheck source=dev_sign_lib.sh
source "$repo_root/packaging/macos/dev_sign_lib.sh"

dest="${DESKAGENT_APP_DEST:-$HOME/Applications/DeskAgent.app}"
build_app="$dev_build_app"
support_dir="${DESKAGENT_SUPPORT_DIR:-$HOME/Library/Application Support/DeskAgent}"
stage_root="${DESKAGENT_STAGE_DIR:-$repo_root/build/install}"
backup_root="${DESKAGENT_BACKUP_DIR:-$support_dir/install-backups}"
state_dir="$support_dir/run"
app_exec="$dest/Contents/MacOS/DeskAgent"

[ -d "$build_app" ] || fail "built app not found: $build_app (run packaging/macos/dev_build.sh)"
[ -x "$build_app/Contents/MacOS/DeskAgent" ] || fail "built app has no executable: $build_app"
# Refuse any build carrying the dev-harness hooks (DESKAGENT_DRAW_SCRIPT,
# DESKAGENT_AUTORUN_PROMPT, DESKAGENT_DRAW_RECORD). Those must never be installed.
if LC_ALL=C grep -aq 'DESKAGENT_DEV_HARNESS_BUILD' "$build_app/Contents/MacOS/DeskAgent"; then
  fail "refusing to install a dev-harness build (built by dev_build.sh for local testing only): $build_app"
fi
first_install=0
if [ ! -d "$dest" ]; then
  [ ! -e "$dest" ] && [ ! -L "$dest" ] || fail "$dest exists but is not an app"
  first_install=1
fi

app_pid_of() {
  pgrep -f "^$app_exec$" 2>/dev/null | head -1 || true
}

is_prompt_running() {
  # Primary signal: one state file per DeskAgent process
  # (prompt-state-<pid>.json), written when a run starts and removed when it
  # ends. Refuse if ANY file names a live DeskAgent process; ignore and remove
  # files whose pid is dead (e.g. after a crash) or no longer is this app.
  if [ -d "$state_dir" ]; then
    local f base pid cmd
    for f in "$state_dir"/prompt-state-*.json; do
      [ -e "$f" ] || continue
      base="$(basename "$f")"
      pid="${base#prompt-state-}"
      pid="${pid%.json}"
      case "$pid" in
        ''|*[!0-9]*)
          rm -f "$f"
          continue
          ;;
      esac
      if kill -0 "$pid" 2>/dev/null; then
        cmd="$(ps -p "$pid" -o comm= 2>/dev/null | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' || true)"
        if [ "$cmd" = "$app_exec" ] || [ "${cmd##*/}" = "DeskAgent" ]; then
          return 0
        fi
      fi
      rm -f "$f"
    done
  fi
  # Fallback for the older installed app (it has no state file): while a
  # prompt is running, PromptAgent holds a "Running a prompt" power assertion.
  # An idle prewarmed claude process does not create one.
  if pmset -g assertions 2>/dev/null \
      | grep -F 'Running a prompt' | grep -F "(DeskAgent)" >/dev/null; then
    return 0
  fi
  return 1
}

is_worker_running() {
  local pid="${1:-}"
  [ -n "$pid" ] || return 1
  # Only direct children of the installed app count. A bundled-Python MCP
  # server started by another Claude session is not a worker.
  ps -axo ppid=,command= | awk -v p="$pid" '$1 == p && /worker\.py/ { found=1 } END { exit !found }'
}

service_pid="$(app_pid_of)"
if is_prompt_running "$service_pid"; then
  fail "a prompt is running; not installing"
fi
if is_worker_running "$service_pid"; then
  fail "a worker is running; not installing"
fi

# Stage the new bundle by cloning the installed app (its Resources, including
# the bundled Python, stay as they are) and replacing the native executable.
# A build that brings its own bundled Python is staged as it is.
rm -rf "$stage_root"
mkdir -p "$stage_root"
stage_app="$stage_root/DeskAgent.app"
stage_source="$dest"
if [ "$first_install" -eq 1 ] || [ -d "$build_app/Contents/Resources/site-packages" ]; then stage_source="$build_app"; fi
cp -cR "$stage_source" "$stage_app" 2>/dev/null || cp -R "$stage_source" "$stage_app"
cp "$build_app/Contents/MacOS/DeskAgent" "$stage_app/Contents/MacOS/DeskAgent"
if [ -f "$build_app/Contents/Info.plist" ]; then
  cp "$build_app/Contents/Info.plist" "$stage_app/Contents/Info.plist"
fi
chmod 0755 "$stage_app/Contents/MacOS/DeskAgent"

if [ "${DESKAGENT_DEV_SIGN:-identity}" = "adhoc" ]; then
  codesign --force --sign - --entitlements "$repo_root/mac/DeskAgent/DeskAgent.entitlements" "$stage_app"
else
  ensure_dev_identity
  sign_with_identity "$stage_app" --entitlements "$repo_root/mac/DeskAgent/DeskAgent.entitlements"
fi
codesign --verify --deep --strict "$stage_app" || fail "staged app failed codesign verification"

# A prompt could have started while we were staging; check once more, then
# stop the old app.
service_pid="$(app_pid_of)"
if is_prompt_running "$service_pid"; then
  rm -rf "$stage_root"
  fail "a prompt started while staging; not installing"
fi
if is_worker_running "$service_pid"; then
  rm -rf "$stage_root"
  fail "a worker started while staging; not installing"
fi
if [ -n "$service_pid" ]; then
  kill -TERM "$service_pid" 2>/dev/null || true
  stopped=0
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    if ! kill -0 "$service_pid" 2>/dev/null; then stopped=1; break; fi
    sleep 0.25
  done
  if [ "$stopped" -ne 1 ]; then
    rm -rf "$stage_root"
    fail "the running app (pid $service_pid) did not exit; not installing"
  fi
fi

mkdir -p "$(dirname "$dest")"
backup_dir=""
if [ "$first_install" -eq 0 ]; then
  # Timestamped backup (newest 3 kept after a successful install).
  mkdir -p "$backup_root"
  stamp="$(date +%Y%m%d-%H%M%S)"
  backup_name="DeskAgent-$stamp"
  if [ -e "$backup_root/$backup_name" ]; then
    suffix=1
    while [ -e "$backup_root/$backup_name-$suffix" ]; do suffix=$((suffix + 1)); done
    backup_name="$backup_name-$suffix"
  fi
  backup_dir="$backup_root/$backup_name"
  mkdir -p "$backup_dir"
  mv "$dest" "$backup_dir/DeskAgent.app" || fail "could not move the old app into the backup"
fi
if ! mv "$stage_app" "$dest"; then
  if [ -n "$backup_dir" ]; then
    mv "$backup_dir/DeskAgent.app" "$dest"
    rmdir "$backup_dir" 2>/dev/null || true
  fi
  fail "could not move the new app into place"
fi
rm -rf "$stage_root"

restore_backup() {
  local reason="$1"
  if [ -z "$backup_dir" ]; then
    rm -rf "$dest"
    fail "the app did not start ($reason); removed it again"
  fi
  printf 'dev_install.sh: new app did not start (%s); restoring backup\n' "$reason" >&2
  rm -rf "$dest"
  mv "$backup_dir/DeskAgent.app" "$dest"
  rmdir "$backup_dir" 2>/dev/null || true
  open "$dest" 2>/dev/null || true
  exit 1
}

open "$dest" 2>/dev/null || restore_backup "open failed"
started_pid=""
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  started_pid="$(pgrep -f "^$dest/Contents/MacOS/DeskAgent$" 2>/dev/null | head -1 || true)"
  if [ -n "$started_pid" ]; then break; fi
  sleep 0.25
done
if [ -z "$started_pid" ]; then
  restore_backup "no running process"
fi
sleep 1.5
if ! kill -0 "$started_pid" 2>/dev/null; then
  restore_backup "process exited"
fi

# Keep the newest 3 backups.
count=0
while IFS= read -r old; do
  count=$((count + 1))
  if [ "$count" -gt 3 ]; then
    rm -rf "$old"
  fi
done < <(ls -1dt "$backup_root"/DeskAgent-* 2>/dev/null || true)

printf 'Installed %s (pid %s)\n' "$dest" "$started_pid"
