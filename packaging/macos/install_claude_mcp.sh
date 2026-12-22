#!/bin/bash
# Register the signed app's bundled stdio server. No shell or credentials at runtime.
set -euo pipefail
app="${1:-$HOME/Applications/DeskAgent.app}"
resources="$app/Contents/Resources"
[[ "$app" = /* && -f "$resources/site-packages/deskagent/claude_mcp.py" ]]
codesign --verify --deep --strict "$app"
claude mcp add --scope user --transport stdio deskagent -- /usr/bin/env -i \
    "HOME=$HOME" PATH=/usr/bin:/bin \
    "$resources/python/bin/python3.12" -IB -c \
    'import sys; sys.path.insert(0,sys.argv[1]); from deskagent.claude_mcp import main; main()' \
    "$resources/site-packages"
