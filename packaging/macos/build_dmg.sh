#!/usr/bin/env bash
# Create an arm64 UDZO DMG with checksum, including install/uninstall notes and
# licenses. Fails safely if the app is not signed or prerequisites are missing.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

[ "$(uname -s)" = "Darwin" ] || fail "build_dmg.sh must run on macOS"
[ "$(uname -m)" = "arm64" ] || fail "DMG build requires Apple silicon arm64"
command -v hdiutil >/dev/null 2>&1 || fail "hdiutil is required"
app="${1:-build/macos/DeskAgent.app}"
out_dir="${DESKAGENT_DMG_OUT:-build/macos}"
[ -d "$app" ] || fail "app bundle not found: $app"
codesign --verify --deep --strict --verbose=2 "$app" >/dev/null 2>&1 \
  || fail "app must be signed before building a release DMG"
spctl -a -vv -t exec "$app" >/dev/null 2>&1 \
  || fail "app must pass Gatekeeper assessment (notarized and stapled) before building a release DMG"

version="$(/usr/libexec/PlistBuddy -c 'Print :CFBundleShortVersionString' "$app/Contents/Info.plist")"
dmg="$out_dir/DeskAgent-${version}-arm64.dmg"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
mkdir -p "$out_dir"
ditto "$app" "$stage/DeskAgent.app"
ln -s /Applications "$stage/Applications"
mkdir -p "$stage/Licenses"
cp packaging/macos/licenses/CuaDriver-LICENSE.txt "$stage/Licenses/"
cp packaging/macos/licenses/CuaDriver-THIRD_PARTY_NOTICES.md "$stage/Licenses/"
cp packaging/macos/INSTALL.txt "$stage/INSTALL.txt" 2>/dev/null || true
rm -f "$dmg"
hdiutil create -volname "DeskAgent" -srcfolder "$stage" -ov -format UDZO -fs APFS "$dmg"
( cd "$out_dir" && shasum -a 256 "$(basename "$dmg")" > "$(basename "$dmg").sha256" )
printf '%s\n' "$dmg"
cat "$dmg.sha256"
