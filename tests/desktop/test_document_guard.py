"""DocumentGuard: protect pre-existing non-empty documents, allow new ones.

Compiles ActionGate.swift and DocumentGuard.swift with the scripted stand-in in
tests/fixtures/document_guard_harness.swift. No screen, AX call or app is used.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "document_guard_harness.swift"

pytestmark = pytest.mark.macos

REASON = (
    "That document already has the owner's text. Make a new one with cmd+n, "
    "unless they asked you to change this one."
)
ALLOW = {"kind": "allow"}
DENY = {"kind": "deny", "reason": REASON}


@pytest.fixture(scope="session")
def harness(tmp_path_factory: pytest.TempPathFactory) -> Path:
    swiftc = shutil.which("swiftc")
    if sys.platform != "darwin" or swiftc is None:
        pytest.skip("needs macOS with swiftc")
    binary = tmp_path_factory.mktemp("document-guard") / "harness"
    built = subprocess.run(
        [
            swiftc,
            "-parse-as-library",
            "-Onone",
            str(MAC / "ActionGate.swift"),
            str(MAC / "DocumentGuard.swift"),
            str(HARNESS),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert built.returncode == 0, built.stderr
    return binary


def run(binary: Path, payload: dict[str, Any]) -> dict[str, Any]:
    done = subprocess.run(
        [str(binary)],
        input=json.dumps(payload) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip())
    assert "error" not in result, result
    assert result["reason"] == REASON
    return result


def begin_run() -> dict[str, Any]:
    return {"op": "beginRun"}


def new_conversation() -> dict[str, Any]:
    return {"op": "newConversation"}


def set_windows(windows: list[int]) -> dict[str, Any]:
    return {"op": "setWindows", "windows": windows}


def set_front_documents(front_documents: dict[str, list[int]]) -> dict[str, Any]:
    return {"op": "setFrontDocuments", "frontDocuments": front_documents}


def check(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"op": "check", "tool": tool, "arguments": arguments}


def observe(tool: str, response: Any, input: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "op": "observe",
        "tool": tool,
        "input": input or {},
        "response": response,
    }


def decisions(result: dict[str, Any]) -> list[dict[str, Any] | None]:
    return [step.get("decision") for step in result["steps"]]


def test_preexisting_nonempty_documents_are_protected_once_per_run(harness: Path) -> None:
    steps = [
        begin_run(),
        check("type_text", {"pid": 100, "window_id": 101, "text": "hello"}),
        check("type_text", {"pid": 100, "window_id": 101, "text": "hello"}),
        check("set_value", {"pid": 100, "window_id": 101, "value": "x"}),
        check("hotkey", {"pid": 100, "window_id": 101, "keys": ["cmd", "a"]}),
        begin_run(),
        check("hotkey", {"pid": 100, "window_id": 101, "keys": ["cmd", "a"]}),
        check(
            "press_key",
            {"pid": 100, "window_id": 101, "key": "a", "modifiers": ["cmd"]},
        ),
        begin_run(),
        check("hotkey", {"pid": 100, "window_id": 101, "keys": ["Command", "A"]}),
        check("type_text", {"pid": 200, "window_id": 102, "text": "in empty"}),
        check("set_value", {"pid": 200, "window_id": 102, "value": "empty"}),
        check("type_text", {"pid": 105, "window_id": 105, "text": "not a doc"}),
        check("type_text", {"app": "TextEdit", "text": "missing window"}),
        check("type_text", {"app": "TextEdit", "text": "missing window"}),
        check("type_text", {"pid": 104, "window_id": 104, "text": "unknown"}),
        check("type_text", {"pid": 104, "window_id": 104, "text": "unknown repeat"}),
        begin_run(),
        check("type_text", {"app": "TextEdit", "text": "missing window new run"}),
    ]
    result = run(
        harness,
        {
            "windows": [101, 102, 104, 105],
            "pids": {"101": 100, "102": 200, "104": 104, "105": 105},
            "docWindows": [101, 102, 104],
            "docApps": ["TextEdit"],
            "text": {"101": True, "102": False, "104": None},
            "steps": steps,
        },
    )
    assert decisions(result) == [
        None,
        DENY,
        ALLOW,
        ALLOW,
        ALLOW,
        None,
        DENY,
        ALLOW,
        None,
        DENY,
        ALLOW,
        ALLOW,
        ALLOW,
        DENY,
        ALLOW,
        DENY,
        ALLOW,
        None,
        DENY,
    ]


def test_batches_and_snapshot_tokens_use_effective_document_target(harness: Path) -> None:
    steps = [
        begin_run(),
        check(
            "run_steps",
            {
                "pid": 200,
                "window_id": 102,
                "steps": [{"tool": "type_text", "args": {"text": "ok"}}],
            },
        ),
        check(
            "run_steps",
            {
                "steps": [
                    {"tool": "click", "args": {"name": "OK"}},
                    {"tool": "type_text", "args": {"pid": 100, "window_id": 101, "text": "x"}},
                ]
            },
        ),
        check("run_steps", {"steps": [{"type_text": {"pid": 200, "window_id": 201, "text": "x"}}]}),
        begin_run(),
        observe(
            "get_window_state",
            {
                "snapshot_id": "s1",
                "pid": 100,
                "window_id": 101,
                "tree_markdown": "- [7] AXTextArea\n",
            },
        ),
        check("type_text", {"element_token": "s1:7", "text": "hello"}),
        check("type_text", {"element_token": "s1:7", "text": "hello"}),
        observe(
            "get_window_state",
            {"snapshot_id": "s2", "tree_markdown": "- [8] AXTextArea\n"},
            {"pid": 200, "window_id": 102},
        ),
        check("type_text", {"element_token": "s2:8", "text": "hello"}),
        check("run_steps", {"steps": [{"type_text": {"element_token": "s2:8", "text": "x"}}]}),
        check(
            "type_text",
            {"element_token": "missing:9", "app": "TextEdit", "text": "hi"},
        ),
    ]
    result = run(
        harness,
        {
            "windows": [101, 102, 201],
            "pids": {"101": 100, "102": 200, "201": 200},
            "docWindows": [101, 102, 201],
            "docApps": ["TextEdit"],
            "text": {"101": True, "102": False, "201": True},
            "steps": steps,
        },
    )
    assert decisions(result) == [
        None,
        ALLOW,
        DENY,
        DENY,
        None,
        None,
        DENY,
        ALLOW,
        None,
        ALLOW,
        ALLOW,
        DENY,
    ]


def test_new_window_is_remembered_until_new_conversation(harness: Path) -> None:
    steps = [
        begin_run(),
        set_windows([101, 301]),
        check("type_text", {"pid": 300, "window_id": 301, "text": "new doc"}),
        check("type_text", {"pid": 300, "window_id": 301, "text": "new doc again"}),
        begin_run(),
        check("type_text", {"pid": 300, "window_id": 301, "text": "still created"}),
        new_conversation(),
        begin_run(),
        check("type_text", {"pid": 300, "window_id": 301, "text": "now existing"}),
        check("type_text", {"pid": 300, "window_id": 301, "text": "repeat"}),
        new_conversation(),
        check("type_text", {"pid": 300, "window_id": 301, "text": "warned again"}),
    ]
    result = run(
        harness,
        {
            "windows": [101],
            "pids": {"101": 100, "301": 300},
            "docWindows": [101, 301],
            "text": {"101": True, "301": True},
            "steps": steps,
        },
    )
    assert decisions(result) == [
        None,
        None,
        ALLOW,
        ALLOW,
        None,
        ALLOW,
        None,
        None,
        DENY,
        ALLOW,
        None,
        DENY,
    ]


def test_app_only_cmd_n_then_type_in_batch_allows(harness: Path) -> None:
    steps = [
        begin_run(),
        check(
            "run_steps",
            {
                "steps": [
                    {"tool": "hotkey", "args": {"app": "TextEdit", "keys": ["cmd", "n"]}},
                    {"tool": "type_text", "args": {"app": "TextEdit", "text": "hello"}},
                ]
            },
        ),
        check(
            "run_steps",
            {
                "steps": [
                    {"invoke_menu": {"app": "TextEdit", "path": ["File", "New"]}},
                    {"type_text": {"app": "TextEdit", "text": "world"}},
                ]
            },
        ),
    ]
    result = run(
        harness,
        {
            "windows": [101],
            "pids": {"101": 100},
            "docWindows": [101],
            "docApps": ["TextEdit"],
            "text": {"101": True},
            "frontDocuments": {"textedit": [100, 101]},
            "steps": steps,
        },
    )
    assert decisions(result) == [None, ALLOW, ALLOW]


def test_batch_without_cmd_n_warns_once_then_repeat_allows(harness: Path) -> None:
    batch = check(
        "run_steps",
        {"steps": [{"tool": "type_text", "args": {"app": "TextEdit", "text": "x"}}]},
    )
    result = run(
        harness,
        {
            "windows": [101],
            "pids": {"101": 100},
            "docWindows": [101],
            "docApps": ["TextEdit"],
            "text": {"101": True},
            "frontDocuments": {"textedit": [100, 101]},
            "steps": [begin_run(), batch, batch],
        },
    )
    assert decisions(result) == [None, DENY, ALLOW]


def test_separate_cmd_n_then_new_front_window_allows_app_and_pid_only_typing(
    harness: Path,
) -> None:
    steps = [
        begin_run(),
        check("hotkey", {"app": "TextEdit", "keys": ["cmd", "n"]}),
        set_windows([101, 301]),
        set_front_documents({"textedit": [300, 301], "pid:300": [300, 301]}),
        check("type_text", {"app": "TextEdit", "text": "hello"}),
        check("type_text", {"pid": 300, "text": "hello"}),
    ]
    result = run(
        harness,
        {
            "windows": [101],
            "pids": {"101": 100, "301": 300},
            "docWindows": [101, 301],
            "docApps": ["TextEdit"],
            "docPids": [300],
            "text": {"101": True, "301": True},
            "frontDocuments": {"textedit": [100, 101]},
            "steps": steps,
        },
    )
    assert decisions(result) == [None, ALLOW, None, None, ALLOW, ALLOW]


def test_prompt_agent_wires_document_guard_and_instruction() -> None:
    agent = (MAC / "PromptAgent.swift").read_text(encoding="utf-8")
    assert "let documents = DocumentGuard()" in agent
    assert "self.gates = gates ?? [speakingGate, documents, gate, clickGate]" in agent
    assert "documents.isDocument = speakingGate.isDocumentTarget" in agent
    assert (
        "for documents in gates.compactMap({ $0 as? DocumentGuard }) { documents.beginRun() }"
        in agent
    )
    assert (
        "for documents in gates.compactMap({ $0 as? DocumentGuard }) { documents.newConversation() }"
        in agent
    )
    assert "documents.observe(tool: tool, input: hook.input, response: hook.toolResponse)" in agent
    assert "make a new document with cmd+n first" in agent
    assert "Never select all and replace text the owner did not mention." in agent

    project = (REPO_ROOT / "mac/DeskAgent.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    assert "path = DocumentGuard.swift;" in project
    assert "/* DocumentGuard.swift in Sources */ = {isa = PBXBuildFile;" in project
    assert "/* DocumentGuard.swift in Sources */," in project
    prompt_tests = (REPO_ROOT / "tests/desktop/test_prompt_bar.py").read_text(encoding="utf-8")
    assert 'str(MAC / "DocumentGuard.swift")' in prompt_tests
