#!/usr/bin/env bash
# Notarize with notarytool, staple and verify via codesign/spctl.
# Fails safely when notarization credentials or a signed artifact are absent.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

[ "$(uname -s)" = "Darwin" ] || fail "notarize.sh must run on macOS"
command -v xcrun >/dev/null 2>&1 || fail "xcrun is required (install Xcode command line tools)"
artifact="${1:-build/macos/DeskAgent-0.1.0-arm64.dmg}"
app="${2:-build/macos/DeskAgent.app}"
[ -e "$artifact" ] || fail "artifact not found: $artifact"
[ -d "$app" ] || fail "signed app bundle not found: $app"
codesign --verify --deep --strict --verbose=2 "$app" >/dev/null 2>&1 \
  || fail "app must be signed before notarization"

profile="${DESKAGENT_NOTARY_KEYCHAIN_PROFILE:-}"
if [ -n "$profile" ]; then
  submit=(xcrun notarytool submit "$artifact" --keychain-profile "$profile" --wait --output-format json)
else
  apple_id="${DESKAGENT_NOTARY_APPLE_ID:-}"
  team_id="${DESKAGENT_NOTARY_TEAM_ID:-}"
  password="${DESKAGENT_NOTARY_PASSWORD:-}"
  if [ -z "$apple_id" ] || [ -z "$team_id" ] || [ -z "$password" ]; then
    fail "set DESKAGENT_NOTARY_KEYCHAIN_PROFILE (preferred) or DESKAGENT_NOTARY_APPLE_ID + DESKAGENT_NOTARY_TEAM_ID + DESKAGENT_NOTARY_PASSWORD"
  fi
  submit=(xcrun notarytool submit "$artifact" --apple-id "$apple_id" --team-id "$team_id" --password "$password" --wait --output-format json)
fi

result="$("${submit[@]}")"
printf '%s\n' "$result" | sed -E 's/("(apple-id|password|auth)"[[:space:]]*:[[:space:]]*")[^"]*"/\1[redacted]"/g' || true
status="$(printf '%s' "$result" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("status",""))')"
[ "$status" = "Accepted" ] || fail "notarization did not return Accepted (status: ${status:-unknown})"

if [ "${artifact##*.}" = "dmg" ]; then
  xcrun stapler staple "$artifact" || fail "stapler could not staple DMG"
  xcrun stapler validate "$artifact" || fail "stapler validation failed for DMG"
fi
xcrun stapler staple "$app" || fail "stapler could not staple app"
xcrun stapler validate "$app" || fail "stapler validation failed for app"
spctl -a -vv -t exec "$app" || fail "spctl rejected the notarized app"
codesign --verify --deep --strict --verbose=2 "$app" || fail "codesign verification failed after notarization"
printf 'Notarized, stapled and verified %s\n' "$artifact"
