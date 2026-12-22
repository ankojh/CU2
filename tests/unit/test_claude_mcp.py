"""Guard Claude Code's boundary without touching a user session."""

import json
import subprocess
from typing import Any

import pytest

from deskagent import claude_mcp as mcp


@pytest.mark.asyncio
async def test_review_defaults_and_surface() -> None:
    tools = {tool.name: tool for tool in await mcp.server.list_tools()}
    assert set(tools) == {"status", "draft", "orders_search", "last_result"}
    for name in ("draft", "orders_search"):
        assert tools[name].input_schema["properties"]["review"]["default"] is False


def test_proposals_use_private_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        assert argv == [str(mcp._HOST), "--mcp-request"]
        assert set(kwargs["env"]) == {"PATH", "HOME"}
        assert kwargs["timeout"] > 0
        calls.append(json.loads(kwargs["input"]))
        return subprocess.CompletedProcess(argv, 0, b"valid\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert mcp.draft("sample.txt", "test") == "valid"
    mcp.orders_search(8123, "test")
    mcp.draft("sample.txt", "test", True)
    mcp.orders_search(8123, "test", True)
    assert [c["action"] for c in calls] == [
        "validate_draft",
        "validate_orders",
        "review_draft",
        "review_orders",
    ]
    assert mcp.draft("sample.txt", "x" * 9000) == "invalid"
    assert len(calls) == 4


def test_filter_host_response(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 0, b"unexpected private output")

    monkeypatch.setattr(subprocess, "run", unexpected)
    assert mcp.status() == "unknown"

    def timeout(*args: Any, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired("host", 6)

    monkeypatch.setattr(subprocess, "run", timeout)
    assert mcp.last_result() == "offline"
