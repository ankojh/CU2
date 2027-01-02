#!/usr/bin/env bash
# Stop and remove the standalone DeskAgent updater LaunchAgent and its files.
# Leaves DeskAgent.app, runs/, install-backups/, and signing/ untouched.
set -euo pipefail

fail() {
  printf 'remove_updater.sh: %s\n' "$*" >&2
  exit 1
}

home_dir="$HOME"
support_dir=""
state_dir=""
plist_dir=""
keep_cache=0
dry_run=0
skip_launchctl=0

while [ $# -gt 0 ]; do
  case "$1" in
    --home) home_dir="${2:-}"; shift 2 ;;
    --support-dir) support_dir="${2:-}"; shift 2 ;;
    --state-dir) state_dir="${2:-}"; shift 2 ;;
    --plist-dir) plist_dir="${2:-}"; shift 2 ;;
    --keep-cache) keep_cache=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    --skip-launchctl) skip_launchctl=1; shift ;;
    -h|--help)
      printf 'Usage: %s [--keep-cache] [--dry-run] [--skip-launchctl]\n' "$0"
      exit 0
      ;;
    *) fail "unknown argument: $1" ;;
  esac
done

support_dir="${support_dir:-$home_dir/Library/Application Support/DeskAgent}"
state_dir="${state_dir:-$support_dir/updater}"
plist_dir="${plist_dir:-$home_dir/Library/LaunchAgents}"
plist_path="$plist_dir/com.deskagent.updater.plist"

if [ "$keep_cache" -eq 0 ] && [ -L "$state_dir" ]; then
  fail "refusing to follow symlink: $state_dir"
fi

if [ "$dry_run" -eq 1 ]; then
  printf 'Dry run: would remove %s' "$plist_path"
  if [ "$keep_cache" -eq 1 ]; then
    printf ' and updater state in %s (keeping cache)\n' "$state_dir"
  else
    printf ' and %s\n' "$state_dir"
  fi
  exit 0
fi

if [ "$skip_launchctl" -eq 0 ] && [ "$(uname -s)" = "Darwin" ]; then
  launchctl bootout "gui/$(id -u)/com.deskagent.updater" >/dev/null 2>&1 || true
fi

rm -f "$plist_path"

if [ "$keep_cache" -eq 1 ]; then
  rm -rf "$state_dir/bin" "$state_dir/build" "$state_dir/stage" "$state_dir/ready" \
    "$state_dir/status.json" "$state_dir/state.json" "$state_dir/install-now" \
    "$state_dir/updater.lock"
else
  rm -rf "$state_dir"
fi

printf 'Removed DeskAgent updater (%s)\n' "$plist_path"
