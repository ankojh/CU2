#!/usr/bin/env bash
# Install a verified DeskAgent.app into /Applications. Never edits TCC or
# grants permissions; prints the manual System Settings steps.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

[ "$(uname -s)" = "Darwin" ] || fail "install.sh must run on macOS"
[ "$(uname -m)" = "arm64" ] || fail "DeskAgent v1 requires Apple silicon arm64"
app_src="${1:-/Volumes/DeskAgent/DeskAgent.app}"
[ -d "$app_src" ] || fail "app bundle not found: $app_src (open the DeskAgent DMG first)"
codesign --verify --deep --strict --verbose=2 "$app_src" >/dev/null 2>&1 \
  || fail "app signature did not verify"
spctl -a -vv -t exec "$app_src" >/dev/null 2>&1 \
  || fail "Gatekeeper rejected the app; only install a notarized release DMG"
[ -w /Applications ] || fail "/Applications is not writable by this user"
target="/Applications/DeskAgent.app"
if [ -e "$target" ]; then
  rm -rf "$target"
fi
ditto "$app_src" "$target"
codesign --verify --deep --strict --verbose=2 "$target"
printf 'Installed %s\n' "$target"
printf 'Next: verify the Cua Driver release is installed at /Applications/CuaDriver.app, then open DeskAgent and use Setup Permissions and Cua Driver.\n'
printf 'Revoke permissions any time in System Settings > Privacy & Security; remove local data with packaging/macos/uninstall.sh.\n'
