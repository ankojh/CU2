#!/usr/bin/env bash
# Re-run ticket-14 release checks and generate sanitized reports/signoffs for a
# clean committed build. Live qualification is never invoked here: reports show
# Linux offline results and macOS missing-platform BLOCKED honestly until a
# physical Apple silicon macOS 14+ host and explicit LIVE=1 run are available.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"

if [ -n "$(git status --porcelain -- . ':(exclude)reports')" ]; then
  echo "BLOCKED: rerun release reports only from a clean committed worktree (reports/ excluded)" >&2
  echo "commit or stash source changes, then rerun this script" >&2
  exit 2
fi

make check
make wheel-smoke
make linux-package
make eval-offline

commit="$(git rev-parse --short HEAD)"
echo "Reports generated for clean build ${commit}:"
echo "  reports/${commit}/linux/"
echo "  reports/${commit}/macos/"
echo "  reports/${commit}/RELEASE.json"
