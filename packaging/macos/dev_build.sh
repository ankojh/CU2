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

# Without Xcode, compile the same sources with the Command Line Tools.
build_with_command_line_tools() {
  local developer sdk="" candidate
  developer="$(xcode-select -p 2>/dev/null)" || fail "install Xcode or the Command Line Tools (xcode-select --install)"
  # From the macOS 27 SDK on, SwiftUI's @State is a macro whose plugin ships
  # only with Xcode, so use the newest macOS 26 SDK.
  for candidate in "$developer"/SDKs/MacOSX26*.sdk; do
    [ -d "$candidate" ] && sdk="$candidate"
  done
  [ -n "$sdk" ] || fail "building without Xcode needs a macOS 26 SDK in $developer/SDKs"
  local flags=(-sdk "$sdk" -target arm64-apple-macos14.0 -swift-version 5
    -O -whole-module-optimization -module-name DeskAgent)
  if [ "${DESKAGENT_DEV_HARNESS:-0}" = "1" ]; then
    flags+=(-D DESKAGENT_DEV_HARNESS)
  fi
  local contents="$dev_build_app/Contents"
  mkdir -p "$contents/MacOS"
  cp "$repo_root/mac/DeskAgent/Info.plist" "$contents/Info.plist"
  if ! xcrun swiftc "${flags[@]}" "$repo_root"/mac/DeskAgent/*.swift \
    -o "$contents/MacOS/DeskAgent" >"$log" 2>&1; then
    grep -E "error:" "$log" | tail -30 >&2 || tail -30 "$log" >&2
    fail "swiftc failed (see $log)"
  fi
}

build_with_xcode() {
  local build_settings=(CONFIGURATION_BUILD_DIR="$products" CODE_SIGNING_ALLOWED=NO)
  if [ "${DESKAGENT_DEV_HARNESS:-0}" = "1" ]; then
    # Opt-in dev-harness build: compiles test-only hooks (scripted draw,
    # autorun prompt, event recorder). dev_install.sh refuses such a build.
    build_settings+=(SWIFT_ACTIVE_COMPILATION_CONDITIONS="DESKAGENT_DEV_HARNESS")
  fi
  if ! xcodebuild \
    -project "$repo_root/mac/DeskAgent.xcodeproj" \
    -scheme DeskAgent \
    -configuration Release \
    -derivedDataPath "$derived" \
    -destination 'platform=macOS,arch=arm64' \
    "${build_settings[@]}" \
    build >"$log" 2>&1; then
    grep -E "error:|\*\* BUILD" "$log" | tail -30 >&2 || tail -30 "$log" >&2
    fail "xcodebuild failed (see $log)"
  fi
}

if xcodebuild -version >/dev/null 2>&1; then
  build_with_xcode
else
  build_with_command_line_tools
fi

app="$dev_build_app"
[ -d "$app" ] || fail "the build did not produce $app"
# A dev-harness build carries a marker so dev_install.sh can refuse it. A
# regular build must not contain any of the harness hooks.
if [ "${DESKAGENT_DEV_HARNESS:-0}" = "1" ]; then
  if ! LC_ALL=C grep -aq 'DESKAGENT_DEV_HARNESS_BUILD' "$app/Contents/MacOS/DeskAgent"; then
    fail "built app is missing the dev-harness marker (SWIFT_ACTIVE_COMPILATION_CONDITIONS not applied)"
  fi
elif LC_ALL=C grep -aq 'DESKAGENT_DEV_HARNESS_BUILD' "$app/Contents/MacOS/DeskAgent"; then
  fail "regular build unexpectedly contains the dev-harness marker"
fi

# Stamp clean hex Git source SHA before signing so the sealed Info.plist carries it.
stamp_source_revision "$app" "$repo_root"

if [ "${DESKAGENT_DEV_SIGN:-identity}" = "adhoc" ]; then
  codesign --force --sign - --entitlements "$repo_root/mac/DeskAgent/DeskAgent.entitlements" "$app"
else
  ensure_dev_identity
  sign_with_identity "$app" --entitlements "$repo_root/mac/DeskAgent/DeskAgent.entitlements"
fi
if ! codesign --verify --strict "$app"; then
  fail "built app failed codesign verification"
fi
printf 'Built %s\n' "$app"
