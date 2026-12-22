#!/usr/bin/env bash
# Locate the built AppKit fixture and exec it with its arguments (--config ...).
# Used by bench/apps/desktop/boundary.py discovery when DESKAGENT_APPKIT_FIXTURE
# is not set explicitly.
set -euo pipefail

fail() {
  printf 'BLOCKED: %s\n' "$*" >&2
  exit 2
}

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
candidates=()
if [ -n "${DESKAGENT_MAC_FIXTURE_APP:-}" ]; then
  candidates+=("$DESKAGENT_MAC_FIXTURE_APP/Contents/MacOS/DeskAgentFixture")
fi
if [ -n "${DESKAGENT_APPKIT_FIXTURE_APP:-}" ]; then
  candidates+=("$DESKAGENT_APPKIT_FIXTURE_APP/Contents/MacOS/DeskAgentFixture")
fi
candidates+=(
  "$repo_root/mac/Fixture/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
  "$repo_root/build/macos/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
  "$repo_root/build/macos/products/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
  "$repo_root/build/ci-fixture-derived/Build/Products/Debug/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
  "$repo_root/build/ci-fixture-derived/Build/Products/Release/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
  "$repo_root/build/macos/derived-fixture/Build/Products/Debug/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
  "$repo_root/build/macos/derived-fixture/Build/Products/Release/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
)
for candidate in "${candidates[@]}"; do
  if [ -x "$candidate" ]; then
    exec "$candidate" "$@"
  fi
done
fail "built AppKit DeskAgentFixture.app was not found; run xcodebuild -project mac/DeskAgent.xcodeproj -scheme Fixture or set DESKAGENT_APPKIT_FIXTURE"
