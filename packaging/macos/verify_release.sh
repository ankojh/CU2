#!/usr/bin/env bash
# Verify the arm64 release artifact and app signature/notarization/checksum.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

[ "$(uname -s)" = "Darwin" ] || fail "verify_release.sh must run on macOS"
[ "$(uname -m)" = "arm64" ] || fail "release verification requires Apple silicon arm64"
app="${1:-build/macos/DeskAgent.app}"
dmg="${2:-build/macos/DeskAgent-0.1.0-arm64.dmg}"
[ -d "$app" ] || fail "app bundle not found: $app"
[ -f "$dmg" ] || fail "DMG not found: $dmg"
[ -f "$dmg.sha256" ] || fail "DMG checksum file is missing"

( cd "$(dirname "$dmg")" && shasum -a 256 -c "$(basename "$dmg").sha256" ) \
  || fail "DMG checksum verification failed"
archs="$(lipo -archs "$app/Contents/MacOS/DeskAgent")"
case " $archs " in
  *" arm64 "*) ;;
  *) fail "DeskAgent executable is not arm64: $archs" ;;
esac
plutil -lint "$app/Contents/Info.plist" >/dev/null || fail "Info.plist invalid"
codesign --verify --deep --strict --verbose=2 "$app" || fail "codesign verification failed"
xcrun stapler validate "$app" || fail "app is not stapled"
spctl -a -vv -t exec "$app" || fail "spctl rejected app"
xcrun stapler validate "$dmg" || fail "DMG is not stapled"
printf 'Release verification passed for %s and %s\n' "$app" "$dmg"
