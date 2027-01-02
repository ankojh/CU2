#!/usr/bin/env bash
# Shared helpers for development builds signed with "DeskAgent Local Signing".
# Sourced by dev_identity.sh, dev_build.sh, dev_install.sh and build_app.sh.

dev_script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
dev_repo_root="${repo_root:-$(cd "$dev_script_dir/../.." && pwd)}"
dev_build_root="${DESKAGENT_MACOS_BUILD_DIR:-$dev_repo_root/build/macos}"
dev_build_app="${DESKAGENT_BUILD_APP:-$dev_build_root/products/DeskAgent.app}"

dev_identity_name="DeskAgent Local Signing"
dev_support_dir="${DESKAGENT_SUPPORT_DIR:-$HOME/Library/Application Support/DeskAgent}"
dev_signing_dir="$dev_support_dir/signing"
dev_keychain="$dev_signing_dir/deskagent-local-signing.keychain-db"
dev_password_file="$dev_signing_dir/password"

# Stamp clean hex Git source SHA into Info.plist for telemetry revision attribution.
# Removes any stale DeskAgentSourceRevision first; skips adding when git is
# unavailable, HEAD is unknown, or the worktree is dirty.
stamp_source_revision() {
  local app="$1"
  local repo="${2:-$dev_repo_root}"
  local plist="$app/Contents/Info.plist"
  [ -f "$plist" ] || return 0
  /usr/libexec/PlistBuddy -c "Delete :DeskAgentSourceRevision" "$plist" >/dev/null 2>&1 || true
  if command -v git >/dev/null 2>&1 \
    && git -C "$repo" rev-parse --is-inside-work-tree >/dev/null 2>&1 \
    && [ -z "$(git -C "$repo" status --porcelain)" ]; then
    local source_rev
    source_rev="$(git -C "$repo" rev-parse --verify --short=12 HEAD 2>/dev/null || true)"
    if [[ "$source_rev" =~ ^[0-9a-f]{7,40}$ ]]; then
      /usr/libexec/PlistBuddy -c "Add :DeskAgentSourceRevision string $source_rev" "$plist"
    fi
  fi
}

# Run a command with a short timeout, killing only our own child. The
# command's output is left visible so failures are not hidden.
run_security() {
  local limit="$1"
  shift
  "$@" &
  local child=$!
  (
    sleep "$limit"
    kill -TERM "$child" 2>/dev/null
    sleep 1
    kill -KILL "$child" 2>/dev/null
  ) >/dev/null 2>&1 &
  local watchdog=$!
  local status=0
  wait "$child" || status=$?
  kill "$watchdog" 2>/dev/null || true
  wait "$watchdog" 2>/dev/null || true
  if [ "$status" -eq 143 ] || [ "$status" -eq 137 ]; then
    printf 'command timed out after %ss\n' "$limit" >&2
    return 124
  fi
  return "$status"
}

# Check that the local identity exists and can be used. Never creates or
# modifies anything in the keychain.
ensure_dev_identity() {
  if [ ! -f "$dev_keychain" ]; then
    printf 'Signing keychain not found at %s. Run packaging/macos/dev_identity.sh first.\n' "$dev_keychain" >&2
    return 1
  fi
  if [ ! -f "$dev_password_file" ]; then
    printf 'Signing password file not found at %s.\n' "$dev_password_file" >&2
    return 1
  fi
  local pw
  pw="$(cat "$dev_password_file")"
  if ! run_security 10 security unlock-keychain -p "$pw" "$dev_keychain" >/dev/null; then
    printf 'Could not unlock signing keychain %s.\n' "$dev_keychain" >&2
    return 1
  fi
  local listing
  if ! listing="$(run_security 10 security find-identity -p codesigning "$dev_keychain")"; then
    printf 'Could not list identities in %s.\n' "$dev_keychain" >&2
    return 1
  fi
  if ! printf '%s\n' "$listing" | grep -F "\"$dev_identity_name\"" >/dev/null; then
    printf 'Identity "%s" not found in %s. Run packaging/macos/dev_identity.sh first.\n' \
      "$dev_identity_name" "$dev_keychain" >&2
    return 1
  fi
  return 0
}

# Fail if the signed target's designated requirement is cdhash-based (which
# changes on every build and loses TCC grants).
verify_not_cdhash() {
  local target="$1"
  local requirement
  if ! requirement="$(run_security 10 codesign -d -r- "$target" 2>&1)"; then
    printf 'Could not read the designated requirement of %s\n' "$target" >&2
    return 1
  fi
  if printf '%s\n' "$requirement" | grep -qi 'cdhash'; then
    printf 'Signed %s but its designated requirement is cdhash-based:\n%s\n' "$target" "$requirement" >&2
    return 1
  fi
  return 0
}

# Sign a bundle or file with the local identity. Tries codesign's --keychain
# directly first; if codesign cannot see the identity without the keychain on
# the search list, appends the keychain for the duration of the command and
# restores the exact previous list on exit, including on failure.
sign_with_identity() (
  local target="$1"
  shift
  if run_security 30 codesign --force --keychain "$dev_keychain" \
      --sign "$dev_identity_name" "$@" "$target"; then
    verify_not_cdhash "$target"
    exit $?
  fi

  local orig=()
  local line
  local listing
  if ! listing="$(run_security 10 security list-keychains -d user)"; then
    printf 'Could not read the keychain search list.\n' >&2
    exit 1
  fi
  while IFS= read -r line; do
    # Each output line is indented and quoted:    "/path/to.keychain-db"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%\"}"
    line="${line#\"}"
    if [ -n "$line" ]; then orig+=("$line"); fi
  done <<< "$listing"

  restored=0
  restore_search_list() {
    if [ "$restored" -eq 0 ]; then
      restored=1
      if ! run_security 10 security list-keychains -d user -s "${orig[@]}"; then
        printf 'Could not restore the keychain search list.\n' >&2
      fi
    fi
  }
  trap restore_search_list EXIT
  if ! run_security 10 security list-keychains -d user -s "${orig[@]}" "$dev_keychain"; then
    printf 'Could not add the signing keychain to the search list.\n' >&2
    exit 1
  fi
  if ! run_security 30 codesign --force --keychain "$dev_keychain" \
      --sign "$dev_identity_name" "$@" "$target"; then
    exit 1
  fi
  verify_not_cdhash "$target"
)
