"""Claude Code stdio tools. Only the running native host can review a proposal."""

import json
import os
import platform
import subprocess
from pathlib import Path

from mcp.server.mcpserver import MCPServer

server = MCPServer("deskagent", log_level="WARNING")
_HOST = Path(__file__).resolve().parents[3] / "MacOS" / "DeskAgent"
_STATES = frozenset(
    {
        "offline",
        "stopped",
        "stopped_lock",
        "stopped_permission_lost",
        "stopped_operator_stop",
        "stopped_pointer_motion",
        "stopped_unknown_origin",
        "stopped_app_exit",
        "stopped_tap_unhealthy",
        "stopped_escape",
        "stopped_proposal_dispatch_failed",
        "start_session",
        "ready",
        "busy",
        "invalid",
        "valid",
        "review_pending",
        "verified",
        "blocked",
        "needs_review",
        "failed",
        "cancelled",
        "running",
        "unknown",
    }
)


def _request(action: str, **fields: str) -> str:
    payload = json.dumps({"action": action, **fields}, ensure_ascii=False).encode()
    if len(payload) > 8192:
        return "invalid"
    try:
        result = subprocess.run(
            [str(_HOST), "--mcp-request"],
            input=payload,
            capture_output=True,
            timeout=6,
            env={"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"},
            check=True,
        )
        state = result.stdout.decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "offline"
    return state if state in _STATES else "unknown"


@server.tool()
def status() -> str:
    """Check DeskAgent on this Mac. start_session means idle; review can open a start prompt.
    If offline open DeskAgent. No screen, window titles or document data are read.
    """
    return _request("status")


@server.tool()
def last_result() -> str:
    """Get the latest session-wide outcome, not proof of a particular request."""
    return _request("result")


@server.tool()
def draft(filename: str, body: str, review: bool = False) -> str:
    """Validate a new plain .txt or .md draft in ~/DeskAgentWorkspace/drafts.
    Use a simple filename and at most 4096 UTF-8 bytes. With review=true, ask
    DeskAgent to show the proposal for human approval. Never overwrites.
    Valid or review_pending does not mean saved. Do not send secrets.
    """
    return _request("review_draft" if review else "validate_draft", filename=filename, body=body)


@server.tool()
def orders_search(port: int, query: str, review: bool = False) -> str:
    """Validate a search on the reviewed local orders fixture on 127.0.0.1.
    Only use a user-specified fixture port. With review=true, request native
    human approval. No search occurs on validation. No records are returned.
    """
    return _request("review_orders" if review else "validate_orders", port=str(port), query=query)


def main() -> None:
    if platform.system() != "Darwin" or not _HOST.is_file():
        raise SystemExit("Run the MCP server from the installed DeskAgent.app")
    os.chdir("/")
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
