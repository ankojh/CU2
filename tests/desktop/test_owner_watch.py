"""Owner input classifier and listen-only watcher fixtures, offline only.

The classifier is compiled from scripts/owner_watch.swift with
-D OWNER_WATCH_LIBRARY; --self-test exercises the CLI without creating an event
tap or posting events. No live app, screen or model is touched.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "owner_watch.swift"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "owner_watch_harness.swift"
DRAW = 0x44524157

pytestmark = pytest.mark.macos


def _compile(swiftc: str, sources: list[str], binary: Path, extra: list[str] | None = None) -> None:
    built = subprocess.run(
        [swiftc, "-parse-as-library", "-Onone", *(extra or []), *sources, "-o", str(binary)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert built.returncode == 0, built.stderr


@pytest.fixture(scope="session")
def classifier_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    swiftc = shutil.which("swiftc")
    if sys.platform != "darwin" or swiftc is None:
        pytest.skip("needs macOS with swiftc")
    binary = tmp_path_factory.mktemp("owner-watch-policy") / "harness"
    _compile(
        swiftc,
        [str(SCRIPT), str(HARNESS)],
        binary,
        ["-D", "OWNER_WATCH_LIBRARY"],
    )
    return binary


@pytest.fixture(scope="session")
def watcher_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    swiftc = shutil.which("swiftc")
    if sys.platform != "darwin" or swiftc is None:
        pytest.skip("needs macOS with swiftc")
    binary = tmp_path_factory.mktemp("owner-watch-cli") / "owner_watch"
    _compile(swiftc, [str(SCRIPT)], binary)
    return binary


def classify(binary: Path, trusted: list[int], cases: list[tuple[int, int]]) -> list[bool]:
    payload = {
        "trusted": trusted,
        "cases": [{"pid": pid, "userData": user_data} for pid, user_data in cases],
    }
    done = subprocess.run(
        [str(binary)],
        input=json.dumps(payload) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip())
    assert len(result["results"]) == len(cases)
    return [row["accept"] for row in result["results"]]


def test_owner_input_policy_classification(classifier_binary: Path) -> None:
    driver_pid, deskagent_pid, unknown_pid = 11, 22, 99
    cases = [
        (0, 0),  # physical/unknown zero origin -> owner
        (unknown_pid, 0),  # unrecognized PID -> owner
        (-1, 0),
        (driver_pid, 0),  # trusted CuaDriver -> not owner
        (deskagent_pid, 0),  # trusted DeskAgent -> not owner
        (0, DRAW),  # synthetic draw tag -> not owner
        (unknown_pid, DRAW),
        (driver_pid, DRAW),
        (0, 12345),  # non-draw metadata tag on unknown origin -> owner
        (driver_pid, 12345),  # trusted PID stays excluded regardless of tag
    ]
    assert classify(classifier_binary, [driver_pid, deskagent_pid], cases) == [
        True,
        True,
        True,
        False,
        False,
        False,
        False,
        False,
        True,
        False,
    ]

    # With no trusted PIDs only the draw tag suppresses; every other origin is owner.
    assert classify(classifier_binary, [], [(0, 0), (0, DRAW), (11, 0)]) == [
        True,
        False,
        True,
    ]


def test_owner_watch_self_test_fixture(watcher_binary: Path) -> None:
    done = subprocess.run(
        [str(watcher_binary), "--self-test"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert done.stderr == ""
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, "self-test emits one decision fixture and creates no tap"
    row = json.loads(lines[0])
    assert row["event"] == "self_test"
    assert row["driver"] is False
    assert row["deskagent"] is False
    assert row["draw"] is False
    assert row["physical"] is True
    assert row["unknown"] is True
    assert row["at"] > 0

    # No eventpost / event tap is created: the CLI returns before tap setup.
    source = SCRIPT.read_text(encoding="utf-8")
    self_test = source.index('if args.contains("--self-test")')
    tap_create = source.index("CGEvent.tapCreate")
    assert self_test < tap_create
    assert "options: .listenOnly" in source
    assert not re.search(r"\.post\(", source)
    assert "CGEventPost" not in source
    assert "keyboardGetUnicodeString" not in source
    assert "keyboardGetStringForEvent" not in source
