#!/usr/bin/env bash
# Build the DeskAgent arm64 app for local development into the ignored build/
# directory and sign it with the local "DeskAgent Local Signing" identity.
# For testing without the keychain, set DESKAGENT_DEV_SIGN=adhoc.
set -euo pipefail

fail() {
  printf 'dev_build.sh: %s\n' "$*" >&2
  exit 1
}

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"
# shellcheck source=dev_sign_lib.sh
source "$repo_root/packaging/macos/dev_sign_lib.sh"

build_root="$dev_build_root"
derived="$build_root/DerivedData"
products="$build_root/products"
log="$build_root/dev_build.log"
mkdir -p "$build_root"
rm -rf "$products"
mkdir -p "$products"

if ! xcodebuild \
  -project "$repo_root/mac/DeskAgent.xcodeproj" \
  -scheme DeskAgent \
  -configuration Release \
  -derivedDataPath "$derived" \
  -destination 'platform=macOS,arch=arm64' \
  CONFIGURATION_BUILD_DIR="$products" \
  CODE_SIGNING_ALLOWED=NO \
  build >"$log" 2>&1; then
  grep -E "error:|\*\* BUILD" "$log" | tail -30 >&2 || tail -30 "$log" >&2
  fail "xcodebuild failed (see $log)"
fi

app="$dev_build_app"
[ -d "$app" ] || fail "xcodebuild did not produce $app"

if [ "${DESKAGENT_DEV_SIGN:-identity}" = "adhoc" ]; then
  codesign --force --sign - "$app"
else
  ensure_dev_identity
  sign_with_identity "$app"
fi
if ! codesign --verify --strict "$app"; then
  fail "built app failed codesign verification"
fi
printf 'Built %s\n' "$app"
