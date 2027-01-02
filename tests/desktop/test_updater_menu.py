"""The DA menu's updater status and Install Now item, and how it is packaged."""

from __future__ import annotations

import plistlib
import re
import subprocess
from pathlib import Path

import pytest
from tests.swift_cache import cached_swift_harness, require_swiftc

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"


@pytest.mark.macos
def test_updater_menu_reads_status_and_writes_the_request() -> None:
    harness = cached_swift_harness(
        require_swiftc(),
        [
            "-parse-as-library",
            "-Onone",
            str(MAC / "UpdaterMenu.swift"),
            str(REPO_ROOT / "tests" / "fixtures" / "updater_menu_harness.swift"),
        ],
    )
    done = subprocess.run([str(harness)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"


def test_app_menu_uses_the_updater_menu() -> None:
    app = (MAC / "App.swift").read_text(encoding="utf-8")
    assert "UpdaterMenu.loadStatus(from: dir)" in app
    assert "UpdaterMenu.requestInstallNow(in: dir, revision: revision)" in app
    assert "#selector(installUpdateMenuClicked)" in app
    will_open = app[app.index("func menuWillOpen") :]
    assert "refreshUpdateMenu()" in will_open[: will_open.index("\n    }")]
    for item in ("updateSeparator", "updateAction", "updateBuild"):
        assert f"{item}.isHidden = true" in app


def test_updater_menu_runs_no_processes() -> None:
    source = (MAC / "UpdaterMenu.swift").read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*", "", source)
    forbidden = r"\bProcess\b|NSTask|posix_spawn|\bsystem\(|popen|\bexecv|/git\b|\"git\""
    assert re.search(forbidden, code) is None
    assert re.search(r"dev_build|build_app|dev_install|xcodebuild", code) is None


def test_updater_menu_hides_fetch_failed() -> None:
    source = (MAC / "UpdaterMenu.swift").read_text(encoding="utf-8")
    assert 'status.lastError == "fetch_failed"' in source


def test_project_compiles_the_updater_menu() -> None:
    project = (REPO_ROOT / "mac/DeskAgent.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    assert project.count("UpdaterMenu.swift in Sources") == 2


def test_launch_agent_template() -> None:
    path = REPO_ROOT / "packaging/improvement/launchd/com.deskagent.updater.plist"
    agent = plistlib.loads(path.read_bytes())
    assert agent["Label"] == "com.deskagent.updater"
    assert agent["StartInterval"] == 300
    assert agent["WatchPaths"] == ["__REQUEST_FILE__"]
    assert agent["RunAtLoad"] is True
    assert agent["Umask"] == 0o077
    assert "KeepAlive" not in agent
    assert agent["ProgramArguments"][:3] == ["__PYTHON__", "__UPDATER_SCRIPT__", "once"]


def test_launch_agent_gives_the_build_a_path_with_uv() -> None:
    path = REPO_ROOT / "packaging/improvement/launchd/com.deskagent.updater.plist"
    agent = plistlib.loads(path.read_bytes())
    assert "PATH" in agent.get("EnvironmentVariables", {})


@pytest.mark.parametrize("name", ["install_updater.sh", "remove_updater.sh"])
def test_updater_scripts_parse(name: str) -> None:
    done = subprocess.run(
        ["bash", "-n", str(REPO_ROOT / "packaging" / "macos" / name)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr


def test_updater_menu_checks_status_file_before_open() -> None:
    source = (MAC / "UpdaterMenu.swift").read_text(encoding="utf-8")
    load_fn = source[source.index("static func loadStatus") :]
    lstat_pos = load_fn.index("lstat(statusURL.path, &preInfo)")
    open_pos = load_fn.index("Darwin.open(statusURL.path")
    assert lstat_pos < open_pos
    precheck = load_fn[lstat_pos:open_pos]
    assert "(preInfo.st_mode & S_IFMT) == S_IFREG" in precheck
    assert "preInfo.st_size <= maxStatusBytes" in precheck
    assert "O_NONBLOCK" in load_fn[open_pos : open_pos + 120]
    for code in ("requirement_mismatch", "release_not_on_main", "install_interrupted"):
        assert f'case "{code}":' in source


def test_updater_menu_writes_displayed_revision_to_install_now() -> None:
    source = (MAC / "UpdaterMenu.swift").read_text(encoding="utf-8")
    assert "static func requestInstallNow(in directory: URL, revision: String) -> Bool" in source
    assert "guard let validated = validatedRevision(revision) else { return false }" in source
    assert r'let bytes = Array("\(validated)\n".utf8)' in source
    app = (MAC / "App.swift").read_text(encoding="utf-8")
    assert "readyUpdateRevision = view.readyRevision" in app
    assert "guard let revision = readyUpdateRevision else { return }" in app


def test_updater_menu_writes_install_now_atomically() -> None:
    source = (MAC / "UpdaterMenu.swift").read_text(encoding="utf-8")
    fn = source[source.index("static func requestInstallNow") :]
    assert "Darwin.mkstemp(" in fn
    assert "Darwin.fsync(fd)" in fn
    assert "Darwin.rename(tmpPath, requestURL.path)" in fn
    assert "Darwin.unlink(tmpPath)" in fn
    assert "O_TRUNC" not in fn
