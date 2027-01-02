"""Paste and the other editing keys in the prompt panel and its dialogs."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from tests.swift_cache import cached_swift_harness, require_swiftc

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"


@pytest.mark.macos
def test_editing_keys_reach_the_text_field() -> None:
    harness = cached_swift_harness(
        require_swiftc(),
        [
            "-parse-as-library",
            "-Onone",
            str(MAC / "EditCommands.swift"),
            str(REPO_ROOT / "tests" / "fixtures" / "edit_commands_harness.swift"),
        ],
    )
    done = subprocess.run([str(harness)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


def test_panel_and_app_use_the_editing_keys() -> None:
    bar = (MAC / "PromptBar.swift").read_text(encoding="utf-8")
    assert "EditCommands.perform(event, on: firstResponder)" in bar
    app = (MAC / "App.swift").read_text(encoding="utf-8")
    assert "NSApp.mainMenu = EditCommands.mainMenu()" in app
    project = (REPO_ROOT / "mac/DeskAgent.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    assert project.count("EditCommands.swift in Sources") == 2
