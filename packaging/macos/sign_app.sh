#!/usr/bin/env bash
# Sign nested Mach-O code files, nested bundles/frameworks bottom-up, then the
# app with Developer ID Application and hardened runtime. Credentials stay in
# the operator's keychain/env; this script never prints or stores them. Fails
# safely when signing is unavailable or prerequisites are missing.
# Written for stock macOS Bash 3.2 compatible loops.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

[ "$(uname -s)" = "Darwin" ] || fail "sign_app.sh must run on macOS"
app="${1:-build/macos/DeskAgent.app}"
[ -d "$app" ] || fail "app bundle not found: $app"
[ -f "mac/DeskAgent/DeskAgent.entitlements" ] || fail "entitlements file is missing"

identity="${DESKAGENT_SIGN_IDENTITY:-}"
[ -n "$identity" ] || fail "set DESKAGENT_SIGN_IDENTITY to a Developer ID Application identity (not stored in the repo)"
case "$identity" in
  "Developer ID Application:"*) ;;
  *) fail "DESKAGENT_SIGN_IDENTITY must name a Developer ID Application identity" ;;
esac

security find-identity -v -p codesigning | grep -F -- "$identity" >/dev/null \
  || fail "signing identity is not present in the login keychain"

macho_count=0
script_count=0

# 1. Sign nested Mach-O files deepest-first. Shebang scripts (pip/Playwright
#    shims) are sealed by the containing bundle and are never passed to codesign.
while IFS= read -r item; do
  [ -n "$item" ] || continue
  kind="$(file -b "$item" || true)"
  case "$kind" in
    *Mach-O*)
      codesign --force --options runtime --timestamp --sign "$identity" "$item"
      macho_count=$((macho_count + 1))
      ;;
    *)
      if [ "$(head -c 2 "$item" 2>/dev/null || true)" = "#!" ]; then
        script_count=$((script_count + 1))
      else
        fail "unexpected nested executable type: $item"
      fi
      ;;
  esac
done < <(
  find "$app/Contents" -mindepth 3 \( -type f -perm -111 -o -name '*.dylib' -o -name '*.so' \) \
    ! -path "$app/Contents/MacOS/DeskAgent" -print \
    | awk '{ print length, $0 }' | sort -rn | cut -d' ' -f2-
)

# 2. Sign nested bundles/frameworks bottom-up (deepest path first), e.g.
#    Python.framework, helper .app/.xpc, resource .bundle directories.
bundle_count=0
while IFS= read -r bundle; do
  [ -n "$bundle" ] || continue
  codesign --force --options runtime --timestamp --sign "$identity" "$bundle"
  bundle_count=$((bundle_count + 1))
done < <(
  find "$app/Contents" -mindepth 2 -type d \
    \( -name '*.framework' -o -name '*.bundle' -o -name '*.xpc' -o -name '*.app' \) -print \
    | awk -F/ '{ print NF, $0 }' | sort -rn | cut -d' ' -f2-
)

# 3. Sign the outer app last with hardened runtime and entitlements.
codesign --force --options runtime --timestamp \
  --entitlements "mac/DeskAgent/DeskAgent.entitlements" \
  --sign "$identity" "$app"
codesign --verify --deep --strict --verbose=2 "$app"
printf 'Signed %s with hardened runtime (%d nested Mach-O, %d nested bundles, %d scripts)\n' \
  "$app" "$macho_count" "$bundle_count" "$script_count"
