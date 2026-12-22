#!/usr/bin/env bash
# Uninstall DeskAgent and optionally remove its local data. Never edits TCC;
# permission revocation remains an explicit user action in System Settings.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

[ "$(uname -s)" = "Darwin" ] || fail "uninstall.sh must run on macOS"
target="/Applications/DeskAgent.app"
if [ -d "$target" ]; then
  pkill -x DeskAgent >/dev/null 2>&1 || true
  rm -rf "$target"
  printf 'Removed %s\n' "$target"
fi

if [ "${1:-}" = "--purge-data" ]; then
  data="$HOME/Library/Application Support/DeskAgent"
  rm -rf "$data"
  printf 'Removed local application data: %s\n' "$data"
  printf 'Keychain credentials are not deleted automatically. Remove them in Keychain Access under service local.deskagent.host, or run:\n'
  printf '  security delete-generic-password -s local.deskagent.host\n'
else
  printf 'Local data kept at ~/Library/Application Support/DeskAgent (re-run with --purge-data to remove).\n'
fi

printf 'Revoke permissions manually in System Settings > Privacy & Security:\n'
printf '  - Accessibility (DeskAgent and CuaDriver)\n'
printf '  - Screen & System Audio Recording (CuaDriver)\n'
printf '  - Input Monitoring (only if you enabled it)\n'
printf 'DeskAgent never modifies TCC or revokes grants silently.\n'
