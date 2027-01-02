#!/usr/bin/env bash
# Install a freshly built DeskAgent into the applications folder:
#   - refuse while a prompt or worker is running (stale state after a crash is ignored)
#   - keep a timestamped backup of the replaced app (newest 3)
#   - sign the staged app with the local identity and verify it deeply
#   - check the staged app satisfies the installed app's designated requirement
#   - record pending swap state before stopping or moving the installed app
#   - swap it in, start it, and restore the backup automatically if it fails to start
#   - keep the pending record until the chosen app (new or rolled-back) survives launch
# With no app installed yet, the built app itself is installed (without the
# bundled Python that the older Advanced session needs; see build_app.sh).
# A complete bundle from build_app.sh (DESKAGENT_BUILD_APP=build/macos/DeskAgent.app)
# replaces the whole app, bundled Python included.
# For testing against a throwaway app, override DESKAGENT_APP_DEST,
# DESKAGENT_BUILD_APP, DESKAGENT_SUPPORT_DIR, DESKAGENT_STAGE_DIR,
# DESKAGENT_BACKUP_DIR and DESKAGENT_PENDING_INSTALL_FILE.
# Never run tests against ~/Applications/DeskAgent.app.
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
pending_file="${DESKAGENT_PENDING_INSTALL_FILE:-$support_dir/install-pending.json}"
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
if [ "$first_install" -eq 1 ] && [ -f "$pending_file" ] \
    && LC_ALL=C grep -qE '"backup_app"[[:space:]]*:[[:space:]]*"[^"]' "$pending_file"; then
  fail "pending install record points to a backup; recover it before installing"
fi

json_escape() {
  local s="${1-}"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  printf '%s' "$s"
}

read_bundle_rev() {
  local app="$1"
  local plist="$app/Contents/Info.plist"
  [ -f "$plist" ] || return 0
  if [ -x /usr/libexec/PlistBuddy ]; then
    /usr/libexec/PlistBuddy -c "Print :DeskAgentSourceRevision" "$plist" 2>/dev/null || true
  fi
}

write_pending_install() {
  local phase="$1" backup_dir_val="$2" backup_app_val="$3" stage_app_val="$4" old_rev="$5" target_rev="$6"
  local pending_parent tmp_file
  pending_parent="$(dirname "$pending_file")"
  mkdir -p "$pending_parent"
  tmp_file="$pending_file.tmp.$$"
  (
    umask 077
    printf '{\n  "backup_app": "%s",\n  "backup_dir": "%s",\n  "dest": "%s",\n  "old_rev": "%s",\n  "phase": "%s",\n  "stage_app": "%s",\n  "target_rev": "%s"\n}\n' \
      "$(json_escape "$backup_app_val")" \
      "$(json_escape "$backup_dir_val")" \
      "$(json_escape "$dest")" \
      "$(json_escape "$old_rev")" \
      "$(json_escape "$phase")" \
      "$(json_escape "$stage_app_val")" \
      "$(json_escape "$target_rev")" >"$tmp_file"
  )
  chmod 0600 "$tmp_file"
  mv -f "$tmp_file" "$pending_file"
}

extract_designated_requirement() {
  local app="$1" raw line
  if ! raw="$(codesign -d -r- "$app" 2>&1)"; then
    return 1
  fi
  # codesign prints "# designated =>" when the requirement is implicit, which is
  # the usual case for a local signing certificate.
  line="$(printf '%s\n' "$raw" | grep -m1 -E '^(# )?designated =>' || true)"
  [ -n "$line" ] || return 1
  printf '%s' "${line#*designated =>}" | sed 's/^[[:space:]]*//'
}

verify_designated_requirement() {
  local installed_app="$1" candidate_app="$2" req
  if ! req="$(extract_designated_requirement "$installed_app")" || [ -z "$req" ]; then
    rm -rf "$stage_root"
    fail "requirement_mismatch: could not read designated requirement of installed app"
  fi
  if ! codesign --verify --deep --strict "-R=$req" "$candidate_app"; then
    rm -rf "$stage_root"
    fail "requirement_mismatch: staged app does not satisfy the installed app's designated requirement"
  fi
}

app_pid_of() {
  pgrep -f "^$app_exec$" 2>/dev/null | head -1 || true
}

is_prompt_running() {
  # Primary signal: one state file per DeskAgent process or worker
  # (prompt-state-<pid>.json or prompt-state-<pid>-<worker>.json), written when
  # a run starts and removed when it ends. Refuse if ANY file names a live
  # DeskAgent process; only remove files whose pid is confirmed dead (ESRCH).
  if [ -d "$state_dir" ]; then
    local f base stem pid worker kill_err cmd
    for f in "$state_dir"/prompt-state-*.json; do
      [ -e "$f" ] || continue
      base="$(basename "$f")"
      stem="${base#prompt-state-}"
      stem="${stem%.json}"
      pid="${stem%%-*}"
      if [ "$stem" != "$pid" ]; then
        worker="${stem#*-}"
        if [ -z "$worker" ]; then
          continue
        fi
      fi
      case "$pid" in
        ''|0|0*|*[!0-9]*)
          continue
          ;;
      esac
      if kill_err="$(kill -0 "$pid" 2>&1)"; then
        # Process is live: never delete its marker.
        if ! cmd="$(ps -p "$pid" -o comm= 2>/dev/null)"; then
          return 0
        fi
        cmd="$(printf '%s' "$cmd" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
        if [ -z "$cmd" ] || [ "$cmd" = "$app_exec" ] || [ "${cmd##*/}" = "DeskAgent" ]; then
          return 0
        fi
        continue
      fi
      case "$kill_err" in
        *"Operation not permitted"*|*"not permitted"*|*"EPERM"*)
          return 0
          ;;
        *"No such process"*|*"ESRCH"*)
          rm -f "$f"
          ;;
        *)
          # Unknown kill failure: fail closed and keep the marker.
          return 0
          ;;
      esac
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

launch_and_confirm() {
  local app="$1"
  started_pid=""
  open "$app" 2>/dev/null || return 1
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    started_pid="$(pgrep -f "^$app/Contents/MacOS/DeskAgent$" 2>/dev/null | head -1 || true)"
    if [ -n "$started_pid" ]; then break; fi
    sleep 0.25
  done
  [ -n "$started_pid" ] || return 1
  sleep 1.5
  kill -0 "$started_pid" 2>/dev/null || return 1
  return 0
}

service_pid="$(app_pid_of)"
if is_prompt_running "$service_pid"; then
  fail "a prompt is running; not installing"
fi
if is_worker_running "$service_pid"; then
  fail "a worker is running; not installing"
fi

path_dev() {
  local p="$1"
  while [ ! -e "$p" ]; do
    local parent
    parent="$(dirname "$p")"
    if [ "$parent" = "$p" ]; then
      return 1
    fi
    p="$parent"
  done
  # GNU stat first: it reads -f as "file system status" and would print that.
  stat -Lc %d "$p" 2>/dev/null || stat -Lf %d "$p" 2>/dev/null
}

# Between volumes mv copies, and a copy can stop half way. Only matters when an
# app in place has to be moved aside.
check_same_volume() {
  [ "$first_install" -eq 0 ] || return 0
  local dest_parent dest_dev stage_dev backup_dev
  dest_parent="$(dirname "$dest")"
  dest_dev="$(path_dev "$dest_parent")" || fail "cross_volume: could not determine filesystem for $dest_parent"
  stage_dev="$(path_dev "$stage_root")" || fail "cross_volume: could not determine filesystem for $stage_root"
  if [ "$dest_dev" != "$stage_dev" ]; then
    fail "cross_volume: app folder ($dest_parent) and stage folder ($stage_root) are on different filesystems"
  fi
  backup_dev="$(path_dev "$backup_root")" || fail "cross_volume: could not determine filesystem for $backup_root"
  if [ "$dest_dev" != "$backup_dev" ]; then
    fail "cross_volume: app folder ($dest_parent) and backup folder ($backup_root) are on different filesystems"
  fi
}

check_same_volume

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

if [ "$first_install" -eq 0 ] && [ "${DESKAGENT_DEV_SIGN:-identity}" != "adhoc" ]; then
  verify_designated_requirement "$dest" "$stage_app"
fi

# A prompt could have started while we were staging and verifying; check once
# more immediately before stopping the old app.
service_pid="$(app_pid_of)"
if is_prompt_running "$service_pid"; then
  rm -rf "$stage_root"
  fail "a prompt started while staging; not installing"
fi
if is_worker_running "$service_pid"; then
  rm -rf "$stage_root"
  fail "a worker started while staging; not installing"
fi

old_rev=""
if [ "$first_install" -eq 0 ]; then
  old_rev="$(read_bundle_rev "$dest")"
fi
target_rev="${DESKAGENT_TARGET_REV:-$(read_bundle_rev "$stage_app")}"

if [ -n "$service_pid" ]; then
  # Record intent before sending TERM so recovery restarts the old app if killed.
  write_pending_install "stopping" "" "" "$stage_app" "$old_rev" "$target_rev"
  kill -TERM "$service_pid" 2>/dev/null || true
  stopped=0
  for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
    if ! kill -0 "$service_pid" 2>/dev/null; then stopped=1; break; fi
    sleep 0.25
  done
  if [ "$stopped" -ne 1 ]; then
    rm -f "$pending_file"
    rm -rf "$stage_root"
    fail "the running app (pid $service_pid) did not exit; not installing"
  fi
fi

mkdir -p "$(dirname "$dest")"
backup_dir=""
backup_app=""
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
  backup_app="$backup_dir/DeskAgent.app"
  mkdir -p "$backup_dir"
  write_pending_install "swapping" "$backup_dir" "$backup_app" "$stage_app" "$old_rev" "$target_rev"
  if ! mv "$dest" "$backup_app"; then
    rmdir "$backup_dir" 2>/dev/null || true
    # Old app may already be stopped: keep pending_file if we stopped it so recovery restarts it.
    if [ -n "$service_pid" ]; then
      write_pending_install "stopping" "" "" "$stage_app" "$old_rev" "$target_rev"
    else
      rm -f "$pending_file"
    fi
    fail "could not move the old app into the backup"
  fi
else
  write_pending_install "swapping" "" "" "$stage_app" "" "$target_rev"
fi

started_pid=""
restore_backup() {
  local reason="$1"
  if [ -z "$backup_dir" ]; then
    rm -rf "$dest"
    rm -f "$pending_file"
    fail "the app did not start ($reason); removed it again"
  fi
  printf 'dev_install.sh: new app did not start (%s); restoring backup\n' "$reason" >&2
  rm -rf "$dest"
  mv "$backup_app" "$dest"
  rmdir "$backup_dir" 2>/dev/null || true
  write_pending_install "rolling_back" "" "" "" "$old_rev" "$old_rev"
  if launch_and_confirm "$dest"; then
    rm -f "$pending_file"
  else
    printf 'dev_install.sh: restored app did not stay running; keeping pending record\n' >&2
  fi
  exit 1
}

if ! mv "$stage_app" "$dest"; then
  if [ -n "$backup_dir" ]; then
    mv "$backup_app" "$dest"
    rmdir "$backup_dir" 2>/dev/null || true
    write_pending_install "rolling_back" "" "" "" "$old_rev" "$old_rev"
    if launch_and_confirm "$dest"; then
      rm -f "$pending_file"
    fi
  elif [ -z "$service_pid" ]; then
    rm -f "$pending_file"
  fi
  fail "could not move the new app into place"
fi
write_pending_install "launching" "$backup_dir" "$backup_app" "$stage_app" "$old_rev" "$target_rev"
rm -rf "$stage_root"

if ! launch_and_confirm "$dest"; then
  restore_backup "did not stay running"
fi

rm -f "$pending_file"

# Keep the newest 3 backups.
count=0
while IFS= read -r old; do
  count=$((count + 1))
  if [ "$count" -gt 3 ]; then
    rm -rf "$old"
  fi
done < <(ls -1dt "$backup_root"/DeskAgent-* 2>/dev/null || true)

printf 'Installed %s (pid %s)\n' "$dest" "$started_pid"
