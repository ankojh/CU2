"""Standalone DeskAgent release updater, driven by a local bare repo and a fake runner.

Git commands run for real against the local repository; the macOS tools and the
build/install scripts are faked, so every test runs offline on Linux.
"""

from __future__ import annotations

import fcntl
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from scripts import deskagent_updater as updater

REPO_ROOT = Path(__file__).resolve().parents[2]
INSTALL_UPDATER = REPO_ROOT / "packaging" / "macos" / "install_updater.sh"
REMOVE_UPDATER = REPO_ROOT / "packaging" / "macos" / "remove_updater.sh"

SPEECH = b"ParakeetTranscriber"
HARNESS = b"DESKAGENT_DEV_HARNESS_BUILD"
NATIVE_FILE = "mac/DeskAgent/App.swift"


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True, timeout=30
    )
    return done.stdout.strip()


def _write(path: Path, data: bytes, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(mode)


def _make_app(app: Path, revision: str | None, executable: bytes) -> None:
    info: dict[str, str] = {"CFBundleIdentifier": "local.deskagent.host"}
    if revision is not None:
        info["DeskAgentSourceRevision"] = revision
    _write(app / "Contents" / "Info.plist", plistlib.dumps(info))
    _write(app / "Contents" / "MacOS" / "DeskAgent", executable, 0o755)


def _make_python_root(root: Path) -> None:
    _write(root / "bin" / "python3.12", b"#!/bin/sh\n", 0o755)


def _make_browsers(root: Path) -> None:
    (root / "chromium-1260").mkdir(parents=True, exist_ok=True)
    (root / "chromium_headless_shell-1260").mkdir(parents=True, exist_ok=True)


def _locked_plist(locked: bool) -> str:
    session = {"kCGSSessionOnConsoleKey": True, "CGSSessionScreenIsLocked": locked}
    return plistlib.dumps({"IOConsoleUsers": [session]}).decode("utf-8")


class Harness:
    """One fake Mac: a release remote, an installed app and a scripted runner."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.work = root / "work"
        self.bare = root / "release.git"
        self.support = root / "DeskAgent Support"
        self.state = self.support / "updater"
        self.app = root / "Applications" / "DeskAgent.app"
        self.now = time.time()
        self.calls: list[tuple[list[str], dict[str, str]]] = []

        self.build_returncode = 0
        self.build_stderr = ""
        self.built_revision: str | None = "HEAD"
        self.built_executable = b"native " + SPEECH
        self.built_resources = True
        self.install_returncode = 0
        self.install_stderr = ""
        self.codesign_verify_returncode = 0
        self.codesign_req_verify_returncode = 0
        self.requirement = '# designated => identifier "local.deskagent.host"'
        self.installed_requirement: str | None = None
        self.open_returncode = 0
        self.open_starts_app = True
        self.open_fail_count = 0
        self.open_dies_on_confirm = False
        self.kill_refuses = False
        self._pgrep_hits_after_open = 0
        self.diff_returncode: int | None = None
        self.diff_stderr = "fatal: diff failed"
        self.assertions = ""
        self.app_pid: str | None = None
        self.process_table = ""
        self.ioreg_returncode = 0
        self.screen_locked = False
        self.hid_idle_ns: int | None = 600_000_000_000
        self.hid_ioreg_returncode = 0
        self.hid_ioreg_output: str | None = None

        self.work.mkdir(parents=True)
        _git(root, "init", "--bare", "--initial-branch=release", str(self.bare))
        _git(self.work, "init", "--initial-branch=release")
        _git(self.work, "remote", "add", "origin", str(self.bare))
        self.base = self.commit(
            {
                "packaging/macos/dev_build.sh": "#!/bin/sh\n",
                "packaging/macos/build_app.sh": "#!/bin/sh\n",
                "packaging/macos/dev_install.sh": "#!/bin/sh\n",
                NATIVE_FILE: "// base\n",
                "docs/readme.md": "base\n",
            }
        )
        _make_app(self.app, self.base[:12], b"installed " + SPEECH)

    # -- release history -------------------------------------------------

    def commit(self, files: Mapping[str, str], *, push_main: bool = True) -> str:
        for name, text in files.items():
            _write(self.work / name, text.encode("utf-8"))
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-m", "change")
        _git(self.work, "push", "--force", "origin", "HEAD:release")
        if push_main:
            _git(self.work, "push", "--force", "origin", "HEAD:main")
        return _git(self.work, "rev-parse", "HEAD")

    def publish(self, path: str = NATIVE_FILE, *, push_main: bool = True) -> str:
        previous = self.work / path
        text = previous.read_text(encoding="utf-8") if previous.is_file() else ""
        return self.commit({path: text + "change\n"}, push_main=push_main)

    # -- runner ----------------------------------------------------------

    def config(self, **overrides: Any) -> updater.UpdaterConfig:
        values: dict[str, Any] = {
            "state_dir": self.state,
            "app_path": self.app,
            "support_dir": self.support,
            "repo_url": str(self.bare),
            "allow_local_repo_url": True,
            "runner": self.run,
            "clock": lambda: self.now,
        }
        values.update(overrides)
        return updater.UpdaterConfig(**values)

    def update(self) -> dict[str, Any]:
        return updater.run_update(self.config())

    def run(
        self,
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        args = list(cmd)
        environment = dict(env or {})
        self.calls.append((args, environment))
        if args[0] == "git":
            if self.diff_returncode is not None and "diff" in args:
                return updater.CommandResult(self.diff_returncode, "", self.diff_stderr)
            done = subprocess.run(
                args, cwd=cwd, env=environment, capture_output=True, text=True, timeout=timeout
            )
            return updater.CommandResult(done.returncode, done.stdout, done.stderr)
        if args[0] == "nice":
            return self._build(Path(args[-1]), cwd, environment)
        if args[0] == "bash":
            return self._install(environment)
        if args[0] == "open":
            self._pgrep_hits_after_open = 0
            if self.open_fail_count > 0:
                self.open_fail_count -= 1
                return updater.CommandResult(1, "", "")
            if self.open_returncode == 0 and self.open_starts_app:
                self.app_pid = "9999"
            return updater.CommandResult(self.open_returncode, "", "")
        if args[0] == "chflags":
            return updater.CommandResult(0, "", "")
        if args[:2] == ["codesign", "--verify"]:
            if any(a.startswith("-R=") for a in args):
                return updater.CommandResult(self.codesign_req_verify_returncode, "", "")
            return updater.CommandResult(self.codesign_verify_returncode, "", "")
        if args[:2] == ["codesign", "-d"]:
            if args[-1] == str(self.app) and self.installed_requirement is not None:
                return updater.CommandResult(0, self.installed_requirement, "")
            if args[-1] == str(self.app):
                return updater.CommandResult(
                    0, 'designated => identifier "local.deskagent.host"', ""
                )
            return updater.CommandResult(0, self.requirement, "")
        if args[:2] == ["kill", "-TERM"]:
            if not self.kill_refuses:
                self.app_pid = None
            return updater.CommandResult(0, "", "")
        if args[:2] == ["ps", "-p"]:
            return updater.CommandResult(0, f"{self.app}/Contents/MacOS/DeskAgent\n", "")
        if args[:2] == ["ps", "-axo"]:
            return updater.CommandResult(0, self.process_table, "")
        if args[0] == "pmset":
            return updater.CommandResult(0, self.assertions, "")
        if args[0] == "pgrep":
            if self.app_pid is None:
                return updater.CommandResult(1, "", "")
            if self.open_dies_on_confirm:
                self._pgrep_hits_after_open += 1
                if self._pgrep_hits_after_open >= 2:
                    self.app_pid = None
                    return updater.CommandResult(1, "", "")
            return updater.CommandResult(0, self.app_pid + "\n", "")
        if args[0] in ("ioreg", "/usr/sbin/ioreg"):
            if "IOHIDSystem" in args:
                if self.hid_ioreg_output is not None:
                    return updater.CommandResult(
                        self.hid_ioreg_returncode, self.hid_ioreg_output, ""
                    )
                body = (
                    "" if self.hid_idle_ns is None else f'    "HIDIdleTime" = {self.hid_idle_ns}\n'
                )
                return updater.CommandResult(self.hid_ioreg_returncode, body, "")
            return updater.CommandResult(
                self.ioreg_returncode, _locked_plist(self.screen_locked), ""
            )
        raise AssertionError(f"unexpected command: {args}")

    def _build(
        self, script: Path, cwd: Path | None, env: Mapping[str, str]
    ) -> updater.CommandResult:
        if self.build_returncode != 0:
            return updater.CommandResult(self.build_returncode, "", self.build_stderr)
        assert cwd is not None
        build_dir = Path(env["DESKAGENT_MACOS_BUILD_DIR"])
        complete = script.name == "build_app.sh"
        app = build_dir / "DeskAgent.app" if complete else build_dir / "products" / "DeskAgent.app"
        revision = self.built_revision
        if revision == "HEAD":
            revision = _git(cwd, "rev-parse", "HEAD")[:12]
        _make_app(app, revision, self.built_executable)
        if complete and self.built_resources:
            resources = app / "Contents" / "Resources"
            _make_python_root(resources / "python")
            (resources / "browser").mkdir(parents=True)
            (resources / "site-packages").mkdir(parents=True)
        return updater.CommandResult(0, "", "")

    def _install(self, env: Mapping[str, str]) -> updater.CommandResult:
        if self.install_returncode != 0:
            return updater.CommandResult(self.install_returncode, "", self.install_stderr)
        destination = Path(env["DESKAGENT_APP_DEST"])
        if destination.exists():
            shutil.rmtree(destination)
        shutil.copytree(env["DESKAGENT_BUILD_APP"], destination)
        pending_env = env.get("DESKAGENT_PENDING_INSTALL_FILE")
        if pending_env:
            pending_path = Path(pending_env)
            if pending_path.exists():
                pending_path.unlink()
        return updater.CommandResult(0, "", "")

    # -- inspection ------------------------------------------------------

    def builds(self) -> list[tuple[str, dict[str, str]]]:
        return [(Path(a[-1]).name, env) for a, env in self.calls if a[0] == "nice"]

    def installs(self) -> list[dict[str, str]]:
        return [env for a, env in self.calls if a[0] == "bash"]

    def installed_revision(self) -> str | None:
        return updater.read_bundle_revision(self.app)

    def executable(self) -> bytes:
        return (self.app / "Contents" / "MacOS" / "DeskAgent").read_bytes()

    def status_file(self) -> dict[str, Any]:
        loaded = json.loads((self.state / "status.json").read_text(encoding="utf-8"))
        assert isinstance(loaded, dict)
        return loaded

    # -- situations ------------------------------------------------------

    def request_install_now(self, contents: str | None = None) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        if contents is None:
            status = self.status_file()
            contents = (status.get("available") or "") + "\n"
        (self.state / "install-now").write_text(contents, encoding="utf-8")

    def record_run(self, age_seconds: float) -> None:
        path = self.support / "runs" / "run.jsonl"
        _write(path, b"{}\n")
        os.utime(path, (self.now - age_seconds, self.now - age_seconds))

    def start_prompt(self) -> Path:
        path = self.support / "run" / f"prompt-state-{os.getpid()}.json"
        _write(path, b"{}")
        return path


@pytest.fixture
def mac(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


# -- revision comparison --------------------------------------------------


def test_up_to_date_builds_nothing(mac: Harness) -> None:
    status = mac.update()
    assert status["state"] == "up_to_date"
    assert status["installed"] == mac.base[:12]
    assert status == mac.status_file()
    assert mac.builds() == [] and mac.installs() == []
    assert stat.S_IMODE((mac.state / "status.json").stat().st_mode) == 0o600
    assert stat.S_IMODE(mac.state.stat().st_mode) == 0o700


def test_newer_release_is_built_and_installed(mac: Harness) -> None:
    head = mac.publish()
    status = mac.update()
    assert status["state"] == "up_to_date"
    assert status["installed"] == head[:12]
    assert status["last_installed_at"] is not None
    assert mac.installed_revision() == head[:12]
    [(script, env)] = mac.builds()
    assert script == "dev_build.sh"
    assert env["DESKAGENT_DEV_SIGN"] == "identity"
    assert "DESKAGENT_DEV_HARNESS" not in env
    [install_env] = mac.installs()
    assert install_env["DESKAGENT_APP_DEST"] == str(mac.app)
    assert install_env["DESKAGENT_STAGE_DIR"] == str(mac.state / "stage")
    assert install_env["DESKAGENT_BACKUP_DIR"] == str(mac.support / "install-backups")
    assert not (mac.state / "ready").exists()


def test_older_release_never_downgrades(mac: Harness) -> None:
    newer = mac.publish()
    mac.update()
    _git(mac.work, "push", "--force", "origin", f"{mac.base}:refs/heads/release")
    mac.calls.clear()
    status = mac.update()
    assert status["state"] == "up_to_date"
    assert status["reason"] == "Installed build already includes the latest release."
    assert mac.installed_revision() == newer[:12]
    assert mac.builds() == [] and mac.installs() == []


def test_unrelated_history_is_blocked(mac: Harness) -> None:
    mac.update()
    _git(mac.work, "checkout", "--orphan", "fresh")
    mac.commit({NATIVE_FILE: "// orphan\n"})
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "unrelated_history")
    assert mac.installed_revision() == mac.base[:12]
    assert mac.builds() == []


def test_installed_revision_missing_from_repo_is_blocked(mac: Harness) -> None:
    _make_app(mac.app, "0123456789ab", b"local " + SPEECH)
    status = mac.update()
    assert status["state"] == "blocked"
    assert status["last_error"] == "installed_revision_missing_in_repo"
    assert mac.builds() == [] and mac.installs() == []


@pytest.mark.parametrize("revision", [None, "not-a-revision"])
def test_unknown_installed_revision_builds_a_complete_bundle(
    mac: Harness, revision: str | None
) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    _make_app(mac.app, revision, b"installed " + SPEECH)
    status = mac.update()
    assert status["state"] == "up_to_date"
    assert [name for name, _ in mac.builds()] == ["build_app.sh"]
    assert mac.installed_revision() == mac.base[:12]


# -- path classification and build dispatch -------------------------------


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        ("mac/DeskAgent/App.swift", "native"),
        ("mac/LocalSpeech/Package.swift", "native"),
        ("mac/DeskAgent.xcodeproj/project.pbxproj", "native"),
        ("packaging/macos/dev_sign_lib.sh", "native"),
        ("src/deskagent/cli.py", "complete"),
        ("src/deskagent/improvement/__init__.py", "complete"),
        ("src/deskagent/improvement/cache.py", "complete"),
        ("src/deskagent/improvement/cache_config.json", "complete"),
        ("pyproject.toml", "complete"),
        ("uv.lock", "complete"),
        ("requirements-dev.txt", "complete"),
        ("profiles/base.json", "complete"),
        ("packaging/macos/build_app.sh", "complete"),
        ("src/deskagent/improvement/telemetry.py", "none"),
        ("docs/macos.md", "none"),
        ("tests/unit/test_x.py", "none"),
        (".github/workflows/ci.yml", "none"),
        ("scripts/deskagent_updater.py", "none"),
    ],
)
def test_classify_changed_paths(path: str, kind: str) -> None:
    assert updater.classify_changed_paths([path]) == kind


def test_classification_takes_the_largest_kind() -> None:
    classify = updater.classify_changed_paths
    assert classify(["docs/a.md", NATIVE_FILE]) == "native"
    assert classify([NATIVE_FILE, "src/deskagent/cli.py"]) == "complete"
    assert classify([]) == "none"


@pytest.mark.parametrize(
    "path",
    [
        "docs/notes.md",
        "tests/unit/test_x.py",
        ".github/workflows/ci.yml",
        "src/deskagent/improvement/telemetry.py",
    ],
)
def test_non_app_changes_build_nothing(mac: Harness, path: str) -> None:
    mac.publish(path)
    status = mac.update()
    assert (status["state"], status["build_kind"]) == ("up_to_date", "none")
    assert mac.builds() == [] and mac.installs() == []


@pytest.mark.parametrize(
    "path",
    ["src/deskagent/improvement/cache.py", "src/deskagent/improvement/cache_config.json"],
)
def test_app_improvement_files_dispatch_the_complete_build(mac: Harness, path: str) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    mac.publish(path)
    assert mac.update()["state"] == "up_to_date"
    [(script, env)] = mac.builds()
    assert script == "build_app.sh"
    assert env["DESKAGENT_MACOS_PYTHON_ROOT"] == str(resources / "python")
    assert env["DESKAGENT_PLAYWRIGHT_BROWSERS"] == str(resources / "browser")


def test_settings_inputs_win_over_the_installed_app(mac: Harness, tmp_path: Path) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    python_root, browsers = tmp_path / "py", tmp_path / "browsers"
    _make_python_root(python_root)
    _make_browsers(browsers)
    mac.state.mkdir(parents=True)
    (mac.state / "settings.json").write_text(
        json.dumps({"python_root": str(python_root), "playwright_browsers": str(browsers)}),
        encoding="utf-8",
    )
    mac.publish("src/deskagent/cli.py")
    mac.update()
    [(_, env)] = mac.builds()
    assert env["DESKAGENT_MACOS_PYTHON_ROOT"] == str(python_root)
    assert env["DESKAGENT_PLAYWRIGHT_BROWSERS"] == str(browsers)


def test_unusable_settings_fall_back_to_the_installed_app(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    mac.state.mkdir(parents=True)
    (mac.state / "settings.json").write_text(
        json.dumps({"python_root": "relative/py", "playwright_browsers": "/does/not/exist"}),
        encoding="utf-8",
    )
    mac.publish("src/deskagent/cli.py")
    mac.update()
    [(_, env)] = mac.builds()
    assert env["DESKAGENT_MACOS_PYTHON_ROOT"] == str(resources / "python")
    assert env["DESKAGENT_PLAYWRIGHT_BROWSERS"] == str(resources / "browser")


@pytest.mark.parametrize(
    ("have_python", "error"),
    [(False, "missing_python_input"), (True, "missing_browser_input")],
)
def test_missing_bundle_inputs_block_the_build(mac: Harness, have_python: bool, error: str) -> None:
    if have_python:
        _make_python_root(mac.app / "Contents" / "Resources" / "python")
    mac.publish("src/deskagent/cli.py")
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", error)
    assert mac.builds() == [] and mac.installs() == []


def test_build_script_exit_2_blocks_a_complete_build(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    mac.publish("src/deskagent/cli.py")
    mac.build_returncode, mac.build_stderr = 2, "BLOCKED: xcodebuild is required"
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "build_blocked")
    assert status["reason"] == "BLOCKED: xcodebuild is required"
    assert status["attempts"] == 0


# -- idle gating ----------------------------------------------------------


def _prompt_state(mac: Harness) -> None:
    mac.start_prompt()


def _assertion(mac: Harness) -> None:
    mac.assertions = 'pid 7(DeskAgent): PreventUserIdleSystemSleep named: "Running a prompt"'


def _worker_child(mac: Harness) -> None:
    mac.app_pid = "4242"
    mac.process_table = " 4242 /x/python3.12 /x/Resources/worker/worker.py\n"


@pytest.mark.parametrize("busy", [_prompt_state, _assertion, _worker_child])
@pytest.mark.parametrize("manual", [False, True])
def test_a_run_in_progress_defers_the_install(mac: Harness, busy: Any, manual: bool) -> None:
    head = mac.publish()
    busy(mac)
    if manual:
        assert mac.update()["state"] == "ready"
        mac.request_install_now()
    status = mac.update()
    assert (status["state"], status["available"]) == ("ready", head[:12])
    assert status["reason"] == "Waiting for the current task to finish."
    assert status["last_error"] == ("prompt_running" if manual else None)
    assert mac.installs() == []
    assert mac.installed_revision() == mac.base[:12]
    assert not (mac.state / "install-now").exists()


def test_state_file_of_a_dead_process_does_not_block(mac: Harness) -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=30)
    _write(mac.support / "run" / f"prompt-state-{child.pid}.json", b"{}")
    mac.publish()
    assert mac.update()["state"] == "up_to_date"


def test_cooldown_after_a_run_then_install_without_rebuilding(mac: Harness) -> None:
    head = mac.publish()
    mac.record_run(age_seconds=100)
    status = mac.update()
    assert status["state"] == "ready"
    assert status["reason"] == "Waiting 5 minutes after the last task."
    assert mac.installs() == []
    mac.now += 201
    assert mac.update()["installed"] == head[:12]
    assert len(mac.builds()) == 1 and len(mac.installs()) == 1


@pytest.mark.parametrize("failed_ioreg", [False, True])
def test_locked_or_unknown_screen_defers(mac: Harness, failed_ioreg: bool) -> None:
    mac.publish()
    if failed_ioreg:
        mac.ioreg_returncode = 1
    else:
        mac.screen_locked = True
    status = mac.update()
    assert status["state"] == "ready"
    assert status["reason"] == "Waiting for the screen to unlock."
    assert mac.installs() == []
    assert (mac.state / "ready" / "DeskAgent.app").is_dir()


def test_install_now_bypasses_cooldown_lock_and_input(mac: Harness) -> None:
    head = mac.publish()
    mac.record_run(age_seconds=1)
    mac.screen_locked = True
    mac.hid_idle_ns = 1_000_000_000
    assert mac.update()["state"] == "ready"
    mac.request_install_now()
    status = mac.update()
    assert status["installed"] == head[:12]
    assert not (mac.state / "install-now").exists()


def test_recent_hid_input_defers_auto_install_then_installs(mac: Harness) -> None:
    head = mac.publish()
    mac.hid_idle_ns = 179_000_000_000
    status = mac.update()
    assert status["state"] == "ready"
    assert status["reason"] == "Waiting for 3 minutes without keyboard or mouse input."
    assert mac.installs() == []
    mac.hid_idle_ns = 180_000_000_000
    assert mac.update()["installed"] == head[:12]
    assert len(mac.builds()) == 1 and len(mac.installs()) == 1


@pytest.mark.parametrize(
    "returncode,output",
    [(1, '"HIDIdleTime" = 999999999999\n'), (0, "no idle key here\n")],
)
def test_unreadable_hid_idle_defers_auto_install_and_manual_skips_it(
    mac: Harness, returncode: int, output: str
) -> None:
    head = mac.publish()
    mac.hid_ioreg_returncode = returncode
    mac.hid_ioreg_output = output
    status = mac.update()
    assert status["state"] == "ready"
    assert status["reason"] == "Waiting for 3 minutes without keyboard or mouse input."
    assert mac.installs() == []
    mac.request_install_now()
    assert mac.update()["installed"] == head[:12]


def test_install_now_during_task_is_remembered_until_task_ends(mac: Harness) -> None:
    head = mac.publish()
    mac.start_prompt()
    assert mac.update()["state"] == "ready"
    mac.request_install_now()
    first = mac.update()
    assert (first["state"], first["last_error"]) == ("ready", "prompt_running")
    assert not (mac.state / "install-now").exists()
    saved = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved["install_requested_sha"] == head
    # Task ends; cooldown, lock, and active input would block an automatic install.
    for state_file in (mac.support / "run").glob("prompt-state-*.json"):
        state_file.unlink()
    mac.record_run(age_seconds=5)
    mac.screen_locked = True
    mac.hid_idle_ns = 1_000_000_000
    second = mac.update()
    assert second["installed"] == head[:12]
    saved_after = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved_after["install_requested_sha"] is None


def test_install_now_request_is_cleared_when_target_commit_changes(mac: Harness) -> None:
    first_head = mac.publish()
    mac.start_prompt()
    assert mac.update()["state"] == "ready"
    mac.request_install_now()
    mac.update()
    saved = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved["install_requested_sha"] == first_head
    second_head = mac.publish()
    for state_file in (mac.support / "run").glob("prompt-state-*.json"):
        state_file.unlink()
    mac.hid_idle_ns = 1_000_000_000
    status = mac.update()
    assert (status["state"], status["available"]) == ("ready", second_head[:12])
    assert status["reason"] == "Waiting for 3 minutes without keyboard or mouse input."
    assert mac.installs() == []
    saved_after = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved_after["install_requested_sha"] is None


def test_offline_fetch_failure_is_recorded_in_status_json(mac: Harness, tmp_path: Path) -> None:
    offline = tmp_path / "offline.git"
    mac.bare.rename(offline)
    try:
        status = mac.update()
        assert (status["state"], status["last_error"]) == ("failed", "fetch_failed")
        on_disk = mac.status_file()
        assert (on_disk["state"], on_disk["last_error"]) == ("failed", "fetch_failed")
    finally:
        offline.rename(mac.bare)


def test_install_now_request_contents_are_ignored(mac: Harness, tmp_path: Path) -> None:
    mac.publish()
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    marker = tmp_path / "pwned"
    payload = f"touch {marker}\n{tmp_path}/evil.app\n{mac.base}\n"
    mac.request_install_now(payload)
    status = mac.update()
    assert status["state"] == "ready"
    assert mac.installs() == []
    assert not (mac.state / "install-now").exists()
    assert not marker.exists()
    for args, env in mac.calls:
        joined = " ".join([*args, *env.values()])
        assert "pwned" not in joined and "evil.app" not in joined


# -- failure handling -----------------------------------------------------


def test_failed_build_keeps_the_installed_app(mac: Harness) -> None:
    mac.publish()
    mac.build_returncode, mac.build_stderr = 1, "noise\ndev_build.sh: swiftc failed"
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("failed", "build_failed")
    assert status["reason"] == "dev_build.sh: swiftc failed"
    assert status["attempts"] == 1
    assert mac.installed_revision() == mac.base[:12]
    assert mac.installs() == []
    assert not (mac.state / "build").exists() and not (mac.state / "ready").exists()


def test_failed_start_is_reported_after_dev_install_restores(mac: Harness) -> None:
    mac.publish()
    before = mac.executable()
    mac.install_returncode = 1
    mac.install_stderr = "dev_install.sh: new app did not start (process exited); restoring backup"
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert "restoring backup" in status["reason"]
    assert status["attempts"] == 1
    assert mac.executable() == before
    assert not (mac.state / "stage").exists() and not (mac.state / "ready").exists()


@pytest.mark.parametrize(
    "message",
    [
        "a prompt is running",
        "a worker is running",
        "a prompt started while staging",
        "a worker started while staging",
    ],
)
def test_busy_dev_install_exit_does_not_burn_a_retry(mac: Harness, message: str) -> None:
    head = mac.publish()
    mac.install_returncode, mac.install_stderr = 1, f"dev_install.sh: {message}; not installing"
    for _ in range(4):
        status = mac.update()
        assert (status["state"], status["attempts"]) == ("ready", 0)
    assert len(mac.builds()) == 1
    mac.install_returncode = 0
    assert mac.update()["installed"] == head[:12]


def test_retry_limit_backoff_and_reset_on_new_commit(mac: Harness) -> None:
    mac.publish()
    mac.build_returncode = 1
    start = mac.now

    assert mac.update()["next_retry_at"] == updater._iso_utc(start + 900)
    mac.now = start + 899
    assert mac.update()["attempts"] == 1
    assert len(mac.builds()) == 1

    mac.now = start + 900
    second = mac.update()
    assert second["attempts"] == 2
    assert second["next_retry_at"] == updater._iso_utc(start + 900 + 3600)
    mac.now = start + 900 + 3599
    mac.update()
    assert len(mac.builds()) == 2

    mac.now = start + 900 + 3600
    third = mac.update()
    assert (third["state"], third["last_error"]) == ("blocked", "retry_limit_reached")
    assert (third["attempts"], third["next_retry_at"]) == (3, None)
    mac.now += 7 * 86400
    assert mac.update()["state"] == "blocked"
    assert len(mac.builds()) == 3

    head = mac.publish()
    mac.build_returncode = 0
    status = mac.update()
    assert (status["installed"], status["attempts"]) == (head[:12], 0)


def test_fetch_failure_does_not_lift_the_retry_limit(mac: Harness, tmp_path: Path) -> None:
    mac.publish()
    mac.build_returncode = 1
    for _ in range(3):
        mac.update()
        mac.now += 4000
    assert mac.status_file()["last_error"] == "retry_limit_reached"

    offline = tmp_path / "offline.git"
    mac.bare.rename(offline)
    assert mac.update()["last_error"] == "fetch_failed"
    offline.rename(mac.bare)
    mac.update()
    assert len(mac.builds()) == 3


def test_interrupted_run_is_cleaned_up_and_recovers(mac: Harness) -> None:
    head = mac.publish()
    for name in ("build", "stage"):
        _write(mac.state / name / "DeskAgent.app" / "partial", b"x")
    # An unfinished "ready" app that state.json never recorded is rebuilt.
    _make_app(mac.state / "ready" / "DeskAgent.app", "ffffffffffff", b"stale")
    status = mac.update()
    assert status["installed"] == head[:12]
    assert len(mac.builds()) == 1
    assert not (mac.state / "build").exists() and not (mac.state / "stage").exists()


def test_lock_contention_returns_locked_out(mac: Harness) -> None:
    mac.request_install_now(mac.base[:12] + "\n")
    fd = os.open(mac.state / "updater.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert mac.update() == {"locked_out": True}
        assert mac.calls == []
        assert (mac.state / "install-now").exists()
    finally:
        os.close(fd)
    assert mac.update()["state"] == "up_to_date"


# -- verification ---------------------------------------------------------


def _lose_speech(mac: Harness) -> None:
    mac.built_executable = b"native without speech"


def _no_stamp(mac: Harness) -> None:
    mac.built_revision = None


def _wrong_stamp(mac: Harness) -> None:
    mac.built_revision = "0123456789ab"


def _harness_build(mac: Harness) -> None:
    mac.built_executable = SPEECH + HARNESS


def _bad_signature(mac: Harness) -> None:
    mac.codesign_verify_returncode = 1


def _cdhash(mac: Harness) -> None:
    mac.requirement = 'designated => cdhash H"0123456789abcdef"'


@pytest.mark.parametrize(
    ("break_build", "state", "error"),
    [
        (_lose_speech, "blocked", "local_speech_lost"),
        (_no_stamp, "blocked", "missing_source_revision"),
        (_wrong_stamp, "blocked", "source_revision_mismatch"),
        (_harness_build, "blocked", "dev_harness_build"),
        (_bad_signature, "failed", "signature_invalid"),
        (_cdhash, "blocked", "signature_cdhash"),
    ],
)
def test_unverified_build_is_never_installed(
    mac: Harness, break_build: Any, state: str, error: str
) -> None:
    mac.publish()
    break_build(mac)
    status = mac.update()
    assert (status["state"], status["last_error"]) == (state, error)
    assert mac.installs() == []
    assert mac.installed_revision() == mac.base[:12]
    assert not (mac.state / "build").exists() and not (mac.state / "ready").exists()
    if state == "blocked":
        mac.update()
        assert len(mac.builds()) == 1


def test_incomplete_complete_bundle_is_refused(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    mac.publish("src/deskagent/cli.py")
    mac.built_resources = False
    status = mac.update()
    assert status["last_error"] == "incomplete_bundle"
    assert mac.installs() == []


def test_native_build_script_stamps_the_source_revision() -> None:
    script = (REPO_ROOT / "packaging/macos/dev_build.sh").read_text(encoding="utf-8")
    assert re.search(r"^stamp_source_revision ", script, re.MULTILINE)
    library = (REPO_ROOT / "packaging/macos/dev_sign_lib.sh").read_text(encoding="utf-8")
    assert "DeskAgentSourceRevision" in library


# -- security -------------------------------------------------------------


@pytest.mark.parametrize(
    "url", ["https://github.com/someone/CU2.git", "file:///tmp/repo", "ext::sh -c id"]
)
def test_unofficial_repo_url_is_refused_before_any_command(mac: Harness, url: str) -> None:
    status = updater.run_update(mac.config(repo_url=url, allow_local_repo_url=False))
    assert (status["state"], status["last_error"]) == ("blocked", "invalid_repo_url")
    assert mac.calls == []


def test_official_url_is_the_default_and_https_only(tmp_path: Path) -> None:
    config = updater.UpdaterConfig(tmp_path, tmp_path, tmp_path)
    assert config.repo_url == "https://github.com/ankojh/CU2.git"
    assert not config.allow_local_repo_url
    assert updater._git_env(config)["GIT_ALLOW_PROTOCOL"] == "https"


def test_tampered_origin_is_refused(mac: Harness, tmp_path: Path) -> None:
    mac.update()
    _git(mac.state / "repo", "remote", "set-url", "origin", str(tmp_path / "evil.git"))
    mac.publish()
    mac.calls.clear()
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "unexpected_remote_url")
    assert not any("fetch" in args for args, _ in mac.calls)
    assert mac.builds() == []


def test_symlinked_status_file_is_refused(mac: Harness, tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep", encoding="utf-8")
    mac.state.mkdir(parents=True)
    (mac.state / "status.json").symlink_to(victim)
    with pytest.raises(updater.UpdaterBlocked) as caught:
        mac.update()
    assert caught.value.code == "unsafe_path"
    assert victim.read_text(encoding="utf-8") == "keep"


def test_symlinked_settings_file_is_ignored(mac: Harness, tmp_path: Path) -> None:
    python_root, browsers = tmp_path / "py", tmp_path / "browsers"
    _make_python_root(python_root)
    _make_browsers(browsers)
    real = tmp_path / "settings.json"
    real.write_text(
        json.dumps({"python_root": str(python_root), "playwright_browsers": str(browsers)}),
        encoding="utf-8",
    )
    mac.state.mkdir(parents=True)
    (mac.state / "settings.json").symlink_to(real)
    mac.publish("src/deskagent/cli.py")
    assert mac.update()["last_error"] == "missing_python_input"


def test_symlinked_install_request_is_not_honoured(mac: Harness, tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep", encoding="utf-8")
    mac.publish()
    mac.screen_locked = True
    mac.state.mkdir(parents=True)
    (mac.state / "install-now").symlink_to(victim)
    assert mac.update()["state"] == "ready"
    assert mac.installs() == []
    assert not (mac.state / "install-now").is_symlink()
    assert victim.read_text(encoding="utf-8") == "keep"


# -- install_updater.sh / remove_updater.sh -------------------------------


def _script(script: Path, home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(script), "--home", str(home), "--dry-run", *args],
        capture_output=True,
        text=True,
        timeout=60,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home)},
    )


def _install_updater(home: Path, *args: str) -> None:
    done = _script(INSTALL_UPDATER, home, "--python", sys.executable, *args)
    assert done.returncode == 0, done.stderr
    assert "launchctl skipped" in done.stdout


def test_install_updater_dry_run(tmp_path: Path) -> None:
    home = tmp_path / "home & <owner>"
    support = home / "Library/Application Support/DeskAgent"
    app = home / "Applications/DeskAgent.app"
    _make_app(app, "abcdef012345", b"app")
    _install_updater(home, "--python-root", "/opt/py", "--playwright-browsers", "/opt/browsers")

    state = support / "updater"
    installed = state / "bin" / "deskagent_updater.py"
    assert installed.read_bytes() == (REPO_ROOT / "scripts/deskagent_updater.py").read_bytes()
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert stat.S_IMODE(installed.stat().st_mode) == 0o700
    assert json.loads((state / "settings.json").read_text(encoding="utf-8")) == {
        "playwright_browsers": "/opt/browsers",
        "python_root": "/opt/py",
    }
    status = json.loads((state / "status.json").read_text(encoding="utf-8"))
    assert (status["v"], status["state"], status["installed"]) == (1, "checking", "abcdef012345")

    plist = plistlib.loads((home / "Library/LaunchAgents/com.deskagent.updater.plist").read_bytes())
    assert plist["ProgramArguments"] == [
        sys.executable,
        str(installed),
        "once",
        "--state-dir",
        str(state),
        "--app-path",
        str(app),
        "--support-dir",
        str(support),
    ]
    assert plist["WatchPaths"] == [str(state / "install-now")]
    assert plist["StartInterval"] == 300

    # Reinstalling keeps earlier settings and status.
    (state / "status.json").write_text("{}", encoding="utf-8")
    _install_updater(home)
    assert (state / "status.json").read_text(encoding="utf-8") == "{}"
    assert "/opt/py" in (state / "settings.json").read_text(encoding="utf-8")


def test_install_updater_refuses_a_symlinked_state_dir(tmp_path: Path) -> None:
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    support = home / "Library/Application Support/DeskAgent"
    support.mkdir(parents=True)
    elsewhere.mkdir()
    (support / "updater").symlink_to(elsewhere)
    done = _script(INSTALL_UPDATER, home, "--python", sys.executable)
    assert done.returncode != 0
    assert list(elsewhere.iterdir()) == []


@pytest.mark.parametrize("keep_cache", [False, True])
def test_remove_updater_leaves_the_app_and_owner_data(tmp_path: Path, keep_cache: bool) -> None:
    home = tmp_path / "home"
    support = home / "Library/Application Support/DeskAgent"
    state = support / "updater"
    plist = home / "Library/LaunchAgents/com.deskagent.updater.plist"
    _install_updater(home)
    kept = [
        home / "Applications/DeskAgent.app/Contents/MacOS/DeskAgent",
        support / "runs/run.jsonl",
        support / "install-backups/DeskAgent-1/marker",
        support / "signing/password",
    ]
    for path in kept:
        _write(path, b"keep")
    _write(state / "repo/HEAD", b"cache")
    for name in ("build/x", "stage/x", "ready/x", "state.json", "install-now", "updater.lock"):
        _write(state / name, b"x")

    dry = _script(REMOVE_UPDATER, home, *(["--keep-cache"] if keep_cache else []))
    assert dry.returncode == 0, dry.stderr
    assert plist.exists() and (state / "state.json").exists()
    done = subprocess.run(
        [
            "bash",
            str(REMOVE_UPDATER),
            "--home",
            str(home),
            "--skip-launchctl",
            *(["--keep-cache"] if keep_cache else []),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert not plist.exists()
    assert all(path.read_bytes() == b"keep" for path in kept)
    if keep_cache:
        assert sorted(p.name for p in state.iterdir()) == ["repo"]
    else:
        assert not state.exists()


# -- review regression tests ----------------------------------------------


def _write_pending(
    mac: Harness,
    *,
    phase: str,
    target_rev: str,
    backup_dir: Path | None = None,
    backup_app: Path | None = None,
    stage_app: Path | None = None,
) -> Path:
    path = mac.state / "pending-install.json"
    _write(
        path,
        json.dumps(
            {
                "phase": phase,
                "dest": str(mac.app),
                "backup_dir": str(backup_dir) if backup_dir else "",
                "backup_app": str(backup_app) if backup_app else "",
                "stage_app": str(stage_app) if stage_app else "",
                "old_rev": mac.base[:12],
                "target_rev": target_rev,
            }
        ).encode("utf-8"),
    )
    return path


def test_interrupted_install_between_backup_and_swap_restores_old_app(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    stage_app = mac.state / "stage" / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(stage_app, head[:12], b"new " + SPEECH)
    pending = _write_pending(
        mac,
        phase="swapping",
        target_rev=head,
        backup_dir=backup_dir,
        backup_app=backup_app,
        stage_app=stage_app,
    )
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("failed", "install_interrupted")
    assert mac.app.is_dir()
    assert mac.installed_revision() == mac.base[:12]
    assert not pending.exists()
    assert not backup_dir.exists()
    assert not (mac.state / "stage").exists()
    assert any(args[:2] == ["open", str(mac.app)] for args, _ in mac.calls)
    assert mac.builds() == [] and mac.installs() == []


def test_interrupted_install_after_swap_before_launch_starts_new_app(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head[:12], b"new " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None
    status = mac.update()
    assert status["state"] == "up_to_date"
    assert status["installed"] == head[:12]
    assert status["last_installed_at"] is not None
    assert not pending.exists()
    assert any(args[:2] == ["open", str(mac.app)] for args, _ in mac.calls)
    assert mac.builds() == [] and mac.installs() == []


def test_interrupted_install_after_swap_restores_if_new_app_fails_to_start(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head[:12], b"broken " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None
    mac.open_fail_count = 1
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert mac.installed_revision() == mac.base[:12]
    assert not pending.exists()
    assert not backup_dir.exists()


def test_interrupted_install_recovery_waits_while_task_running(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    stage_app = mac.state / "stage" / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(stage_app, head[:12], b"new " + SPEECH)
    pending = _write_pending(
        mac,
        phase="swapping",
        target_rev=head,
        backup_dir=backup_dir,
        backup_app=backup_app,
        stage_app=stage_app,
    )
    mac.start_prompt()
    status = mac.update()
    assert status["state"] == "ready"
    assert pending.exists()
    assert stage_app.is_dir()
    assert backup_app.is_dir()
    assert not mac.app.exists()
    assert not any(args[0] == "open" for args, _ in mac.calls)


def test_dev_install_records_and_clears_pending_install_and_checks_requirement() -> None:
    script = (REPO_ROOT / "packaging/macos/dev_install.sh").read_text(encoding="utf-8")
    assert 'write_pending_install "swapping"' in script
    assert 'write_pending_install "launching"' in script
    assert 'write_pending_install "stopping"' in script
    assert script.index('write_pending_install "stopping"') < script.index(
        'kill -TERM "$service_pid"'
    )
    assert script.index('write_pending_install "swapping"') < script.index(
        'mv "$dest" "$backup_app"'
    )
    assert script.index('mv "$stage_app" "$dest"') < script.index(
        'write_pending_install "launching"'
    )
    assert script.index("verify_designated_requirement") < script.index('kill -TERM "$service_pid"')
    assert script.index('is_prompt_running "$service_pid"') < script.index(
        'kill -TERM "$service_pid"'
    )
    # Run the real helper functions with a fake codesign.
    done = subprocess.run(
        [
            "bash",
            "-c",
            r"""
set -euo pipefail
source_script="$1"
eval "$(awk '/^extract_designated_requirement\(\) \{/,/^\}/' "$source_script")"
eval "$(awk '/^verify_designated_requirement\(\) \{/,/^\}/' "$source_script")"
stage_root="$(mktemp -d)"
trap 'rm -rf "$stage_root"' EXIT
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
codesign() {
  if [ "$1" = "-d" ]; then
    printf 'Executable=/old/DeskAgent\n# designated => identifier "local.deskagent.host" and leaf = H"aaa"\n'
    return 0
  fi
  if [ "$1" = "--verify" ] && [ "$4" = '-R=identifier "local.deskagent.host" and leaf = H"aaa"' ]; then
    return "${FAKE_REQ_RC:-0}"
  fi
  return 99
}
verify_designated_requirement /old.app /new.app
FAKE_REQ_RC=1
if (verify_designated_requirement /old.app /new.app) 2>"$stage_root.err"; then
  exit 2
fi
grep -q "requirement_mismatch" "$stage_root.err"
test ! -e "$stage_root"
rm -f "$stage_root.err"
""",
            "_",
            str(REPO_ROOT / "packaging/macos/dev_install.sh"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr


def test_designated_requirement_mismatch_blocks_native_build(mac: Harness) -> None:
    mac.publish()
    mac.codesign_req_verify_returncode = 1
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "requirement_mismatch")
    assert mac.installs() == []
    assert mac.installed_revision() == mac.base[:12]
    assert any(
        any(a == '-R=identifier "local.deskagent.host"' for a in args) for args, _ in mac.calls
    )
    mac.update()
    assert len(mac.builds()) == 1


def test_designated_requirement_mismatch_from_dev_install_blocks_commit(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    mac.publish("src/deskagent/cli.py")
    mac.install_returncode = 1
    mac.install_stderr = (
        "dev_install.sh: requirement_mismatch: staged app does not satisfy designated requirement"
    )
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "requirement_mismatch")
    assert not (mac.state / "ready").exists()
    assert mac.installed_revision() == mac.base[:12]
    mac.update()
    assert len(mac.builds()) == 1


def test_cached_ready_build_is_not_reused_for_different_kind_or_base(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    head = mac.publish(NATIVE_FILE)
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    assert [name for name, _ in mac.builds()] == ["dev_build.sh"]
    saved = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved["ready_sha"] == head
    assert saved["ready_base_sha"] == mac.base
    assert saved["ready_build_kind"] == "native"

    # Simulate a changed ready build kind / installed base for the same target SHA.
    saved["ready_base_sha"] = "0" * 40
    (mac.state / "state.json").write_text(json.dumps(saved), encoding="utf-8")
    mac.screen_locked = False
    assert mac.update()["installed"] == head[:12]
    assert [name for name, _ in mac.builds()] == ["dev_build.sh", "dev_build.sh"]

    # Now test actual escalation: older base -> head touches Python, so cached native must not be reused.
    older_base = mac.base
    _make_app(mac.app, older_base[:12], b"installed " + SPEECH)
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    mac.commit({NATIVE_FILE: "// native\n"})
    py_head = mac.publish("src/deskagent/cli.py")
    # Seed a stale native ready cache for py_head.
    _make_app(mac.state / "ready" / "DeskAgent.app", py_head[:12], b"stale native " + SPEECH)
    stale_state = {
        "target_sha": py_head,
        "ready_sha": py_head,
        "ready_base_sha": older_base,
        "ready_build_kind": "native",
    }
    (mac.state / "state.json").write_text(json.dumps(stale_state), encoding="utf-8")
    mac.calls.clear()
    status = mac.update()
    assert status["installed"] == py_head[:12]
    assert [name for name, _ in mac.builds()] == ["build_app.sh"]


def test_pre_install_recheck_catches_tampered_ready_app_and_dirty_checkout(mac: Harness) -> None:
    mac.publish()
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    # Tamper with ready app stamp (with matching manifest) to verify pre-install bundle check.
    _make_app(mac.state / "ready" / "DeskAgent.app", "0123456789ab", b"tampered " + SPEECH)
    updater._write_bundle_manifest(
        mac.state / updater.READY_MANIFEST_FILENAME,
        mac.state / "ready" / "DeskAgent.app",
        target_sha=mac.status_file()["available"]
        if len(mac.status_file()["available"]) == 40
        else json.loads((mac.state / "state.json").read_text(encoding="utf-8"))["target_sha"],
        build_kind="native",
    )
    mac.screen_locked = False
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "source_revision_mismatch")
    assert mac.installs() == []
    assert not (mac.state / "ready").exists()

    # Fresh target: dirty checkout right before install refuses install and clears ready.
    mac.publish()
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    (mac.state / "checkout" / "stray.txt").write_text("dirty", encoding="utf-8")
    mac.screen_locked = False
    status2 = mac.update()
    assert (status2["state"], status2["last_error"]) == ("failed", "checkout_failed")
    assert mac.installs() == []
    assert not (mac.state / "ready").exists()


def test_worker_marker_file_defers_updater_and_dev_install_preserves_live_markers(
    mac: Harness, tmp_path: Path
) -> None:
    head = mac.publish()
    worker_marker = mac.support / "run" / f"prompt-state-{os.getpid()}-worker1.json"
    _write(worker_marker, b"{}")
    status = mac.update()
    assert (status["state"], status["available"]) == ("ready", head[:12])
    assert status["reason"] == "Waiting for the current task to finish."
    assert worker_marker.exists()
    assert mac.installs() == []

    # Real dev_install.sh is_prompt_running behavior on worker, non-app live, and dead markers.
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait(timeout=30)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    live_worker = run_dir / f"prompt-state-{os.getpid()}-worker1.json"
    dead_worker = run_dir / f"prompt-state-{dead.pid}-worker1.json"
    _write(live_worker, b"{}")
    _write(dead_worker, b"{}")
    done = subprocess.run(
        [
            "bash",
            "-c",
            r"""
set -euo pipefail
source_script="$1"
state_dir="$2"
app_exec="$3"
eval "$(awk '/^is_prompt_running\(\) \{/,/^\}/' "$source_script")"
ps() { printf '%s\n' "$FAKE_COMM"; }
pmset() { return 0; }
# Live worker marker naming DeskAgent must report running and stay on disk.
FAKE_COMM="$app_exec" is_prompt_running
# Live worker marker naming a different process must NOT be deleted.
if FAKE_COMM="/bin/other" is_prompt_running; then exit 2; fi
""",
            "_",
            str(REPO_ROOT / "packaging/macos/dev_install.sh"),
            str(run_dir),
            str(mac.app / "Contents/MacOS/DeskAgent"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    assert live_worker.exists()
    assert not dead_worker.exists()


def test_install_now_clicked_for_a_is_dropped_if_b_arrives_same_check(mac: Harness) -> None:
    first = mac.publish()
    mac.hid_idle_ns = 1_000_000_000
    status_a = mac.update()
    assert (status_a["state"], status_a["available"]) == ("ready", first[:12])
    # Owner clicks Install Now while A is ready, then B lands before updater runs.
    mac.request_install_now()
    second = mac.publish()
    status_b = mac.update()
    assert (status_b["state"], status_b["available"]) == ("ready", second[:12])
    assert status_b["reason"] == "Waiting for 3 minutes without keyboard or mouse input."
    assert mac.installs() == []
    saved = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved["install_requested_sha"] is None


def test_rename_from_app_dir_to_docs_still_triggers_complete_build(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    mac.commit({"src/deskagent/renamed_mod.py": "VALUE = 1\n" * 20})
    _make_app(mac.app, _git(mac.work, "rev-parse", "HEAD")[:12], b"installed " + SPEECH)
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    _git(mac.work, "mv", "src/deskagent/renamed_mod.py", "docs/renamed_mod.md")
    _git(mac.work, "commit", "-m", "move app module to docs")
    _git(mac.work, "push", "--force", "origin", "HEAD:release")
    _git(mac.work, "push", "--force", "origin", "HEAD:main")
    moved_head = _git(mac.work, "rev-parse", "HEAD")
    status = mac.update()
    assert status["installed"] == moved_head[:12]
    assert [name for name, _ in mac.builds()] == ["build_app.sh"]


def test_diff_failure_respects_retry_backoff_and_limit(mac: Harness) -> None:
    mac.publish()
    mac.diff_returncode = 128
    start = mac.now
    first = mac.update()
    assert (first["state"], first["last_error"], first["attempts"]) == ("failed", "diff_failed", 1)
    assert sum(1 for args, _ in mac.calls if "diff" in args) == 1

    mac.calls.clear()
    mac.now = start + 899
    assert mac.update()["attempts"] == 1
    assert not any("diff" in args for args, _ in mac.calls)
    assert not any(
        args[-3:] == ["rev-parse", "--verify", f"{mac.base[:12]}^{{commit}}"]
        for args, _ in mac.calls
    )

    mac.now = start + 900
    assert mac.update()["attempts"] == 2
    mac.now = start + 900 + 3600
    third = mac.update()
    assert (third["state"], third["last_error"]) == ("blocked", "retry_limit_reached")
    mac.calls.clear()
    mac.now += 7 * 86400
    assert mac.update()["state"] == "blocked"
    assert not any("diff" in args for args, _ in mac.calls)


def test_release_commit_not_on_origin_main_is_refused(mac: Harness) -> None:
    head = mac.publish(push_main=False)
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "release_not_on_main")
    assert mac.builds() == [] and mac.installs() == []
    assert mac.installed_revision() == mac.base[:12]

    # Once origin/main includes the commit, updating proceeds normally.
    _git(mac.work, "push", "--force", "origin", "HEAD:main")
    status2 = mac.update()
    assert status2["state"] == "up_to_date"
    assert status2["installed"] == head[:12]


# -- second review regression tests ---------------------------------------


def test_dev_install_keeps_pending_record_until_rollback_launch_survives() -> None:
    script = (REPO_ROOT / "packaging/macos/dev_install.sh").read_text(encoding="utf-8")
    restore = script[script.index("restore_backup()") : script.index('if ! mv "$stage_app"')]
    rollback = restore[restore.index('mv "$backup_app" "$dest"') :]
    assert 'if launch_and_confirm "$dest"; then' in rollback
    assert 'rm -f "$pending_file"' in rollback
    assert rollback.index('launch_and_confirm "$dest"') < rollback.index('rm -f "$pending_file"')
    # Also run launch_and_confirm with a fake app that exits before the confirm check.
    done = subprocess.run(
        [
            "bash",
            "-c",
            r"""
set -euo pipefail
source_script="$1"
eval "$(awk '/^launch_and_confirm\(\) \{/,/^\}/' "$source_script")"
open() { return 0; }
sleep() { return 0; }
pgrep() { printf '4242
'; }
kill() { return "${FAKE_ALIVE_RC:-0}"; }
launch_and_confirm /fake.app
FAKE_ALIVE_RC=1
if launch_and_confirm /fake.app; then
  exit 2
fi
""",
            "_",
            str(REPO_ROOT / "packaging/macos/dev_install.sh"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr


def test_interrupted_stop_restarts_old_app_and_clears_pending(mac: Harness) -> None:
    head = mac.publish()
    pending = _write_pending(mac, phase="stopping", target_rev=head)
    mac.app_pid = None
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("failed", "install_interrupted")
    assert mac.installed_revision() == mac.base[:12]
    assert not pending.exists()
    assert any(args[:2] == ["open", str(mac.app)] for args, _ in mac.calls)
    assert mac.builds() == [] and mac.installs() == []


def test_failed_recovery_keeps_pending_record_and_retries_with_backoff(mac: Harness) -> None:
    head = mac.publish()
    _make_app(mac.app, head[:12], b"new " + SPEECH)
    pending = _write_pending(mac, phase="launching", target_rev=head)
    mac.app_pid = None
    mac.open_dies_on_confirm = True
    start = mac.now

    first = mac.update()
    assert (first["state"], first["last_error"], first["attempts"]) == (
        "failed",
        "install_interrupted",
        1,
    )
    assert pending.exists()
    assert first["next_retry_at"] == updater._iso_utc(start + 900)

    # Inside backoff window: do not retry launching yet.
    mac.calls.clear()
    mac.now = start + 899
    second = mac.update()
    assert second["attempts"] == 1
    assert not any(args[0] == "open" for args, _ in mac.calls)
    assert pending.exists()

    # After backoff, app survives full launch check -> clears pending and finishes.
    mac.open_dies_on_confirm = False
    mac.now = start + 900
    third = mac.update()
    assert third["state"] == "up_to_date"
    assert third["installed"] == head[:12]
    assert not pending.exists()


def test_interrupted_swap_rollback_failure_keeps_pending_record(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    pending = _write_pending(
        mac, phase="swapping", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None
    mac.open_returncode = 1
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert mac.installed_revision() == mac.base[:12]
    assert pending.exists()


def test_damaged_cached_complete_build_is_discarded_and_rebuilt(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    head = mac.publish("src/deskagent/cli.py")
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    assert [name for name, _ in mac.builds()] == ["build_app.sh"]
    manifest_path = mac.state / updater.READY_MANIFEST_FILENAME
    assert manifest_path.is_file()
    # Add a file under site-packages and record it by rebuilding once via fixture hook.
    site_pkg = mac.state / "ready" / "DeskAgent.app" / "Contents" / "Resources" / "site-packages"
    mod = site_pkg / "important.py"
    _write(mod, b"print('ok')\n")
    updater._write_bundle_manifest(
        manifest_path,
        mac.state / "ready" / "DeskAgent.app",
        target_sha=head,
        build_kind="complete",
    )
    # Delete the file under site-packages without touching the stamp or folders.
    mod.unlink()
    mac.screen_locked = False
    status = mac.update()
    assert status["installed"] == head[:12]
    assert [name for name, _ in mac.builds()] == ["build_app.sh", "build_app.sh"]
    assert not manifest_path.exists()


def test_cached_complete_build_symlink_target_change_rebuilds(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    head = mac.publish("src/deskagent/cli.py")
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    ready_app = mac.state / "ready" / "DeskAgent.app"
    link = ready_app / "Contents" / "Resources" / "site-packages" / "link"
    link.symlink_to("target_a")
    updater._write_bundle_manifest(
        mac.state / updater.READY_MANIFEST_FILENAME,
        ready_app,
        target_sha=head,
        build_kind="complete",
    )
    link.unlink()
    link.symlink_to("target_b")
    mac.screen_locked = False
    status = mac.update()
    assert status["installed"] == head[:12]
    assert [name for name, _ in mac.builds()] == ["build_app.sh", "build_app.sh"]


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "   \n",
        "1\n",
        "not-hex\n",
        "abcdef\n",
        "0" * 65,
    ],
)
def test_install_now_ignores_invalid_or_empty_payloads(mac: Harness, payload: str) -> None:
    mac.publish()
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    mac.request_install_now(payload)
    status = mac.update()
    assert status["state"] == "ready"
    assert mac.installs() == []
    assert not (mac.state / "install-now").exists()


def test_install_now_rejects_wrong_revision(mac: Harness) -> None:
    first = mac.publish()
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    mac.request_install_now(mac.base[:12] + "\n")
    status = mac.update()
    assert status["state"] == "ready"
    assert mac.installs() == []
    # Exact displayed revision succeeds.
    mac.request_install_now(first[:12] + "\n")
    assert mac.update()["installed"] == first[:12]


# -- third review regression tests ----------------------------------------


def test_recovery_runs_survival_check_on_already_running_new_app(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head[:12], b"flaky " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    # New app is visible on the first pgrep hit, then exits before the survival check.
    mac.app_pid = "5555"
    mac.open_dies_on_confirm = True
    status = mac.update()
    assert status["state"] != "up_to_date"
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert mac.installed_revision() == mac.base[:12]
    assert not backup_dir.exists()
    # Restored old app died on its confirm check too (open_dies_on_confirm still True),
    # so pending record stays until the restored app actually survives launch.
    assert pending.exists()

    # Once the restored old app survives launch, recovery clears pending without
    # falsely claiming the new update is up_to_date.
    mac.open_dies_on_confirm = False
    mac.now += 900
    status2 = mac.update()
    assert status2["state"] == "failed"
    assert mac.installed_revision() == mac.base[:12]
    assert not pending.exists()


def test_interrupted_first_install_with_no_app_or_backup_proceeds_normally(mac: Harness) -> None:
    # Save valid complete inputs outside app_path so a complete build can succeed.
    py_root = mac.root / "py_inputs"
    browsers = mac.root / "browser_inputs"
    _make_python_root(py_root)
    _make_browsers(browsers)
    mac.state.mkdir(parents=True, exist_ok=True)
    (mac.state / "settings.json").write_text(
        json.dumps({"python_root": str(py_root), "playwright_browsers": str(browsers)}),
        encoding="utf-8",
    )
    shutil.rmtree(mac.app)
    head = mac.publish()
    pending = _write_pending(mac, phase="swapping", target_rev=head)
    status = mac.update()
    assert status["state"] == "up_to_date"
    assert status["installed"] == head[:12]
    assert not pending.exists()
    assert [name for name, _ in mac.builds()] == ["build_app.sh"]
    assert len(mac.installs()) == 1


def test_restored_app_relaunch_uses_own_backoff_and_ignores_blocked_update(mac: Harness) -> None:
    head = mac.publish()
    # Mark the update itself as permanently blocked with attempts=3.
    _write(
        mac.state / "state.json",
        json.dumps(
            {
                "target_sha": head,
                "attempts": 3,
                "blocked_sha": head,
                "blocked_error": "retry_limit_reached",
                "blocked_reason": "Stopped after 3 attempts",
            }
        ).encode("utf-8"),
    )
    pending = _write_pending(mac, phase="rolling_back", target_rev=mac.base)
    mac.app_pid = None
    mac.open_returncode = 1
    start = mac.now
    for i in range(1, 6):
        status = mac.update()
        assert status["state"] == "failed", f"iteration {i} blocked: {status}"
        assert status["next_retry_at"] is not None
        assert pending.exists()
        saved = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
        # Update attempts and blocked state are untouched.
        assert saved["attempts"] == 3
        assert saved["blocked_sha"] == head
        assert saved["recovery_attempts"] == i
        mac.now += 7200
    assert mac.now > start
    # When open recovers, the restored app launches and clears pending.
    mac.open_returncode = 0
    recovered = mac.update()
    assert recovered["state"] == "failed"
    assert not pending.exists()
    saved_after = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved_after["recovery_attempts"] == 0
    assert saved_after["recovery_next_retry_at"] is None


def _app_can_start(app: Path) -> bool:
    if app.is_symlink() or not app.is_dir():
        return False
    executable = app / "Contents" / "MacOS" / "DeskAgent"
    try:
        st = os.lstat(executable)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or (stat.S_IMODE(st.st_mode) & 0o111) == 0:
        return False
    plist = app / "Contents" / "Info.plist"
    try:
        data = plistlib.loads(plist.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError, TypeError):
        return False
    return isinstance(data, dict)


def _pending_has_usable_backup(pending_path: Path) -> bool:
    if not pending_path.is_file():
        return False
    try:
        data = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    backup = data.get("backup_app") if isinstance(data, dict) else None
    return isinstance(backup, str) and bool(backup) and _app_can_start(Path(backup))


@pytest.mark.parametrize("phase", ["stopping", "swapping", "launching", "rolling_back"])
@pytest.mark.parametrize("app_state", ["missing", "old", "new", "exec_missing_alive"])
@pytest.mark.parametrize("has_backup", [False, True])
@pytest.mark.parametrize("backoff_pending", [False, True])
def test_recovery_phase_matrix_never_blocks_forever(
    tmp_path: Path, phase: str, app_state: str, has_backup: bool, backoff_pending: bool
) -> None:
    mac = Harness(tmp_path)
    head = mac.publish()
    backup_dir: Path | None = None
    backup_app: Path | None = None
    if has_backup:
        backup_dir = mac.support / "install-backups" / "DeskAgent-1"
        backup_app = backup_dir / "DeskAgent.app"
        _make_app(backup_app, mac.base[:12], b"backup " + SPEECH)
    if app_state == "missing":
        shutil.rmtree(mac.app)
    elif app_state == "new":
        _make_app(mac.app, head[:12], b"new " + SPEECH)
    elif app_state == "exec_missing_alive":
        _make_app(mac.app, head[:12], b"new " + SPEECH)
        (mac.app / "Contents" / "MacOS" / "DeskAgent").unlink()
    target_rev = mac.base if phase == "rolling_back" else head
    pending = _write_pending(
        mac,
        phase=phase,
        target_rev=target_rev,
        backup_dir=backup_dir,
        backup_app=backup_app,
    )
    mac.app_pid = "5555" if app_state == "exec_missing_alive" else None
    if backoff_pending:
        mac.state.mkdir(parents=True, exist_ok=True)
        (mac.state / "state.json").write_text(
            json.dumps(
                {
                    "recovery_attempts": 1,
                    "recovery_next_retry_at": mac.now + 3600,
                    "last_error": "install_interrupted",
                    "reason": "Waiting to retry launch.",
                }
            ),
            encoding="utf-8",
        )

    had_startable_app = (app_state in ("old", "new")) or has_backup

    def assert_invariant() -> None:
        assert (
            not had_startable_app or _app_can_start(mac.app) or _pending_has_usable_backup(pending)
        ), (phase, app_state, has_backup, backoff_pending)

    if app_state in ("missing", "exec_missing_alive") and not has_backup:
        py_root = mac.root / "py_inputs"
        browsers = mac.root / "browser_inputs"
        _make_python_root(py_root)
        _make_browsers(browsers)
        mac.state.mkdir(parents=True, exist_ok=True)
        (mac.state / "settings.json").write_text(
            json.dumps({"python_root": str(py_root), "playwright_browsers": str(browsers)}),
            encoding="utf-8",
        )

    # First run with launch failing temporarily: never ends in blocked, and either
    # clears pending (nothing to recover) or sets a clear next_retry_at.
    mac.open_returncode = 1
    if not (app_state == "missing" and not has_backup):
        for _ in range(4):
            status = mac.update()
            assert_invariant()
            assert status["state"] != "blocked", (phase, app_state, has_backup, status)
            if not pending.exists():
                break
            assert status["next_retry_at"] is not None
            mac.now += 7200

    # Now launch works: ends with a runnable app and pending cleared.
    mac.open_returncode = 0
    if app_state == "exec_missing_alive" and not has_backup:
        # Without a backup and with a broken bundle, a newer release repairs the app.
        mac.publish()
    mac.now += 7200
    final = mac.update()
    assert_invariant()
    assert final["state"] != "blocked", (phase, app_state, has_backup, final)
    assert not pending.exists()
    assert _app_can_start(mac.app)


def test_unreadable_pending_record_explains_no_backup_safety(mac: Harness) -> None:
    pending = mac.state / "pending-install.json"
    _write(pending, b"{not json")
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "install_interrupted")
    assert "without a backup" in status["reason"]
    assert pending.exists()


def test_cached_build_exec_bit_change_rebuilds(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    head = mac.publish("src/deskagent/cli.py")
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    ready_app = mac.state / "ready" / "DeskAgent.app"
    helper = ready_app / "Contents" / "Resources" / "site-packages" / "tool.sh"
    _write(helper, b"#!/bin/sh\n", 0o755)
    updater._write_bundle_manifest(
        mac.state / updater.READY_MANIFEST_FILENAME,
        ready_app,
        target_sha=head,
        build_kind="complete",
    )
    # Strip executable bit without changing size, content, or symlink targets.
    helper.chmod(0o644)
    mac.screen_locked = False
    status = mac.update()
    assert status["installed"] == head[:12]
    assert [name for name, _ in mac.builds()] == ["build_app.sh", "build_app.sh"]


def test_old_v1_manifest_without_exec_bits_rebuilds(mac: Harness) -> None:
    resources = mac.app / "Contents" / "Resources"
    _make_python_root(resources / "python")
    _make_browsers(resources / "browser")
    head = mac.publish("src/deskagent/cli.py")
    mac.screen_locked = True
    assert mac.update()["state"] == "ready"
    manifest_path = mac.state / updater.READY_MANIFEST_FILENAME
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    saved["v"] = 1
    manifest_path.write_text(json.dumps(saved), encoding="utf-8")
    mac.screen_locked = False
    status = mac.update()
    assert status["installed"] == head[:12]
    assert [name for name, _ in mac.builds()] == ["build_app.sh", "build_app.sh"]


# -- fourth review regression tests ---------------------------------------


def test_unlaunchable_current_install_without_backup_installs_newer_release(mac: Harness) -> None:
    head1 = mac.publish()
    _make_app(mac.app, head1[:12], b"broken " + SPEECH)
    pending = _write_pending(mac, phase="launching", target_rev=head1)
    # Seed build/ and stage/ markers to verify an open recovery does not wipe them early.
    build_marker = mac.state / "build" / "keep.txt"
    stage_marker = mac.state / "stage" / "keep.txt"
    _write(build_marker, b"build")
    _write(stage_marker, b"stage")
    mac.app_pid = None

    def failing_open_for_head1(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        if cmd[0] == "open" and mac.installed_revision() == head1[:12]:
            return updater.CommandResult(1, "", "")
        return mac.run(cmd, cwd, env, timeout)

    # While release is still head1, recovery status with next_retry_at is returned
    # and pending-install.json, build/, and stage/ stay untouched.
    first = updater.run_update(mac.config(runner=failing_open_for_head1))
    assert (first["state"], first["last_error"]) == ("failed", "install_interrupted")
    assert first["next_retry_at"] is not None
    assert pending.exists()
    assert build_marker.exists()
    assert stage_marker.exists()
    assert mac.builds() == [] and mac.installs() == []

    # Advance past recovery backoff and publish head2 (which starts fine).
    # In the same cycle: head1 fails to launch again, then head2 is fetched,
    # built, and installed with the normal backup dir and pending replaced/cleared.
    mac.now += 900
    head2 = mac.publish()
    second = updater.run_update(mac.config(runner=failing_open_for_head1))
    assert second["state"] == "up_to_date"
    assert second["installed"] == head2[:12]
    assert mac.installed_revision() == head2[:12]
    assert not pending.exists()
    assert [name for name, _ in mac.builds()] == ["dev_build.sh"]
    [install_env] = mac.installs()
    assert install_env["DESKAGENT_BACKUP_DIR"] == str(mac.support / "install-backups")
    assert install_env["DESKAGENT_PENDING_INSTALL_FILE"] == str(pending)
    saved = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved["recovery_attempts"] == 0
    assert saved["recovery_next_retry_at"] is None


def test_unlaunchable_restored_old_app_installs_newer_release(mac: Harness) -> None:
    pending = _write_pending(mac, phase="rolling_back", target_rev=mac.base)
    build_marker = mac.state / "build" / "keep.txt"
    stage_marker = mac.state / "stage" / "keep.txt"
    _write(build_marker, b"build")
    _write(stage_marker, b"stage")
    mac.app_pid = None

    def failing_open_for_base(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        if cmd[0] == "open" and mac.installed_revision() == mac.base[:12]:
            return updater.CommandResult(1, "", "")
        return mac.run(cmd, cwd, env, timeout)

    # While release matches the unlaunchable restored base, stay on recovery status.
    first = updater.run_update(mac.config(runner=failing_open_for_base))
    assert (first["state"], first["last_error"]) == ("failed", "install_interrupted")
    assert first["next_retry_at"] is not None
    assert pending.exists()
    assert build_marker.exists()
    assert stage_marker.exists()
    assert mac.builds() == [] and mac.installs() == []

    # Even while inside recovery backoff, a newer release head2 is fetched, built,
    # and installed instead of leaving the restored old app broken indefinitely.
    head2 = mac.publish()
    mac.now += 60
    second = updater.run_update(mac.config(runner=failing_open_for_base))
    assert second["state"] == "up_to_date"
    assert second["installed"] == head2[:12]
    assert mac.installed_revision() == head2[:12]
    assert not pending.exists()
    assert [name for name, _ in mac.builds()] == ["dev_build.sh"]
    [install_env] = mac.installs()
    assert install_env["DESKAGENT_BACKUP_DIR"] == str(mac.support / "install-backups")
    assert install_env["DESKAGENT_PENDING_INSTALL_FILE"] == str(pending)
    saved = json.loads((mac.state / "state.json").read_text(encoding="utf-8"))
    assert saved["recovery_attempts"] == 0
    assert saved["recovery_next_retry_at"] is None


@pytest.mark.parametrize("phase", ["launching", "rolling_back"])
def test_partly_deleted_new_bundle_without_stamp_restores_backup(mac: Harness, phase: str) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    # Leave a partly deleted bundle with no Info.plist (no readable revision stamp).
    _write(mac.app / "Contents" / "MacOS" / "DeskAgent", b"partial", 0o755)
    target_rev = mac.base if phase == "rolling_back" else head
    pending = _write_pending(
        mac,
        phase=phase,
        target_rev=target_rev,
        backup_dir=backup_dir,
        backup_app=backup_app,
    )
    mac.app_pid = None

    def failing_open_for_partial(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        if cmd[0] == "open" and mac.installed_revision() is None:
            return updater.CommandResult(1, "", "")
        return mac.run(cmd, cwd, env, timeout)

    status = updater.run_update(mac.config(runner=failing_open_for_partial))
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert mac.installed_revision() == mac.base[:12]
    assert not pending.exists()
    assert not backup_dir.exists()
    assert mac.app_pid == "9999"


# -- fifth review regression tests ----------------------------------------


def test_living_process_with_missing_executable_stops_and_restores_backup(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head[:12], b"new " + SPEECH)
    (mac.app / "Contents" / "MacOS" / "DeskAgent").unlink()
    pending = _write_pending(
        mac, phase="launching", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = "5555"

    status = mac.update()
    assert status["state"] != "up_to_date"
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert mac.installed_revision() == mac.base[:12]
    assert _app_can_start(mac.app)
    assert not pending.exists()
    assert not backup_dir.exists()
    kill_idx = next(i for i, (args, _) in enumerate(mac.calls) if args == ["kill", "-TERM", "5555"])
    open_idx = next(
        i for i, (args, _) in enumerate(mac.calls) if args[:2] == ["open", str(mac.app)]
    )
    assert kill_idx < open_idx


def test_living_process_with_invalid_signature_stops_and_restores_backup(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head[:12], b"bad-sig " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = "5555"
    timeouts: list[float] = []

    def bad_sig_for_dest(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        if list(cmd) == ["codesign", "--verify", "--deep", "--strict", str(mac.app)]:
            timeouts.append(timeout)
            return updater.CommandResult(1, "", "invalid signature")
        return mac.run(cmd, cwd, env, timeout)

    status = updater.run_update(mac.config(runner=bad_sig_for_dest))
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert timeouts and all(t > 0 for t in timeouts)
    assert mac.installed_revision() == mac.base[:12]
    assert not pending.exists()
    assert not backup_dir.exists()
    assert any(args == ["kill", "-TERM", "5555"] for args, _ in mac.calls)


def test_missing_app_restores_backup_when_its_signature_check_fails(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    pending = _write_pending(
        mac, phase="swapping", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.codesign_verify_returncode = 124

    mac.update()

    assert mac.installed_revision() == mac.base[:12]
    assert not pending.exists()


def test_living_process_with_broken_bundle_never_stopped_while_task_running(mac: Harness) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head[:12], b"new " + SPEECH)
    (mac.app / "Contents" / "MacOS" / "DeskAgent").unlink()
    pending = _write_pending(
        mac, phase="launching", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = "5555"
    pmset_calls = 0

    def becomes_busy_before_kill(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        nonlocal pmset_calls
        if list(cmd[:3]) == ["pmset", "-g", "assertions"]:
            pmset_calls += 1
            if pmset_calls >= 2:
                return updater.CommandResult(0, "   pid 5555(DeskAgent): Running a prompt\n", "")
        return mac.run(cmd, cwd, env, timeout)

    status = updater.run_update(mac.config(runner=becomes_busy_before_kill))
    assert status["state"] == "ready"
    assert status["reason"] == "Waiting for the current task to finish."
    assert not any(args[0] == "kill" for args, _ in mac.calls)
    assert pending.exists()
    assert backup_app.is_dir()


def test_living_process_with_broken_bundle_kill_refuses_keeps_backup_and_blocks_newer_release(
    mac: Harness,
) -> None:
    head1 = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head1[:12], b"new " + SPEECH)
    (mac.app / "Contents" / "MacOS" / "DeskAgent").unlink()
    pending = _write_pending(
        mac, phase="launching", target_rev=head1, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = "5555"
    mac.kill_refuses = True
    mac.publish()  # head2 is available

    status = mac.update()
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert status["next_retry_at"] is not None
    assert pending.exists()
    assert _pending_has_usable_backup(pending)
    assert mac.builds() == [] and mac.installs() == []

    # Inside the recovery backoff window, do not send TERM again.
    mac.calls.clear()
    mac.now += 60
    second = mac.update()
    assert (second["state"], second["last_error"]) == ("failed", "install_failed")
    assert second["next_retry_at"] == status["next_retry_at"]
    assert not any(args[0] == "kill" for args, _ in mac.calls)
    assert mac.builds() == [] and mac.installs() == []

    # Once backoff expires, TERM is retried.
    mac.now += 900
    mac.update()
    assert any(args == ["kill", "-TERM", "5555"] for args, _ in mac.calls)


def test_living_process_with_broken_bundle_without_backup_allows_newer_release(
    mac: Harness,
) -> None:
    head1 = mac.publish()
    _make_app(mac.app, head1[:12], b"new " + SPEECH)
    (mac.app / "Contents" / "MacOS" / "DeskAgent").unlink()
    pending = _write_pending(mac, phase="launching", target_rev=head1)
    mac.app_pid = "5555"

    first = mac.update()
    assert (first["state"], first["last_error"]) == ("failed", "install_interrupted")
    assert first["next_retry_at"] is not None
    assert pending.exists()
    assert not any(args[0] == "kill" for args, _ in mac.calls)

    head2 = mac.publish()
    mac.app_pid = None
    second = mac.update()
    assert second["state"] == "up_to_date"
    assert second["installed"] == head2[:12]
    assert _app_can_start(mac.app)
    assert not pending.exists()


def _make_installer_stubs(mac: Harness) -> Path:
    """Stub the macOS commands so the real dev_install.sh can run on Linux."""
    stub_bin = mac.root / "stub-bin"
    stub_bin.mkdir()
    pid_file = mac.root / "fake-app.pid"
    _write(
        stub_bin / "security",
        b"""#!/bin/sh
if [ "$1" = "find-identity" ]; then
  echo '  1) DEADBEEF "DeskAgent Local Signing"'
fi
exit 0
""",
        0o755,
    )
    _write(stub_bin / "codesign", b"#!/bin/sh\nexit 0\n", 0o755)
    _write(stub_bin / "pmset", b"#!/bin/sh\nexit 0\n", 0o755)
    _write(stub_bin / "ps", b"#!/bin/sh\nexit 0\n", 0o755)
    _write(stub_bin / "sleep", b"#!/bin/sh\nexit 0\n", 0o755)
    _write(
        stub_bin / "open",
        f"""#!/bin/sh
if [ "${{STUB_OPEN_RC:-0}}" -ne 0 ]; then
  exit "$STUB_OPEN_RC"
fi
echo "$$" > "{pid_file}"
exit 0
""".encode(),
        0o755,
    )
    _write(
        stub_bin / "pgrep",
        f"""#!/bin/sh
if [ -f "{pid_file}" ]; then
  cat "{pid_file}"
  exit 0
fi
exit 1
""".encode(),
        0o755,
    )
    signing_dir = mac.support / "signing"
    _write(signing_dir / "deskagent-local-signing.keychain-db", b"dummy")
    _write(signing_dir / "password", b"dummy")
    return stub_bin


def test_relaunch_backoff_does_not_skip_usable_backup_with_real_dev_install(mac: Harness) -> None:
    stub_bin = _make_installer_stubs(mac)

    # Simulate active relaunch backoff while a newer swap moved the old app to backup.
    head1 = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    pending = _write_pending(
        mac, phase="swapping", target_rev=head1, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.state.mkdir(parents=True, exist_ok=True)
    (mac.state / "state.json").write_text(
        json.dumps(
            {
                "recovery_attempts": 1,
                "recovery_next_retry_at": mac.now + 3600,
                "last_error": "install_interrupted",
                "reason": "Waiting to retry launch.",
            }
        ),
        encoding="utf-8",
    )
    # Provide complete build inputs so a broken updater that skips the backup
    # actually builds head2 and invokes real dev_install.sh as a first install.
    py_root = mac.root / "py_inputs"
    browsers = mac.root / "browser_inputs"
    _make_python_root(py_root)
    _make_browsers(browsers)
    (mac.state / "settings.json").write_text(
        json.dumps({"python_root": str(py_root), "playwright_browsers": str(browsers)}),
        encoding="utf-8",
    )
    head2 = mac.publish()
    mac.app_pid = None

    def runner_with_real_dev_install(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        if cmd[0] == "bash":
            run_env = dict(env or {})
            run_env["PATH"] = f"{stub_bin}:{run_env.get('PATH', '/usr/bin:/bin')}"
            run_env["STUB_OPEN_RC"] = "1"
            done = subprocess.run(
                [cmd[0], str(REPO_ROOT / "packaging" / "macos" / "dev_install.sh")],
                cwd=REPO_ROOT,
                env=run_env,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return updater.CommandResult(done.returncode, done.stdout, done.stderr)
        return mac.run(cmd, cwd, env, timeout)

    status = updater.run_update(mac.config(runner=runner_with_real_dev_install))
    assert (status["state"], status["last_error"]) == ("failed", "install_interrupted")
    assert mac.installed_revision() == mac.base[:12]
    assert _app_can_start(mac.app)
    assert not pending.exists()
    assert not backup_dir.exists()
    assert mac.builds() == [] and mac.installs() == []

    # Defense-in-depth: real dev_install.sh directly refuses a first install when
    # pending_file still points to a backup, leaving pending_file intact.
    direct_backup_dir = mac.support / "install-backups" / "DeskAgent-direct"
    direct_backup_app = direct_backup_dir / "DeskAgent.app"
    direct_backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(direct_backup_app))
    direct_pending = _write_pending(
        mac,
        phase="swapping",
        target_rev=head2,
        backup_dir=direct_backup_dir,
        backup_app=direct_backup_app,
    )
    built_app = mac.root / "built-head2" / "DeskAgent.app"
    _make_app(built_app, head2[:12], b"head2 " + SPEECH)
    direct_env = {
        "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "HOME": str(mac.root),
        "DESKAGENT_APP_DEST": str(mac.app),
        "DESKAGENT_BUILD_APP": str(built_app),
        "DESKAGENT_SUPPORT_DIR": str(mac.support),
        "DESKAGENT_STAGE_DIR": str(mac.state / "stage"),
        "DESKAGENT_BACKUP_DIR": str(mac.support / "install-backups"),
        "DESKAGENT_PENDING_INSTALL_FILE": str(direct_pending),
        "DESKAGENT_TARGET_REV": head2,
        "DESKAGENT_DEV_SIGN": "identity",
        "STUB_OPEN_RC": "1",
    }
    direct = subprocess.run(
        ["bash", str(REPO_ROOT / "packaging" / "macos" / "dev_install.sh")],
        cwd=REPO_ROOT,
        env=direct_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert direct.returncode != 0
    assert "backup" in direct.stderr
    assert direct_pending.exists()
    assert direct_backup_app.is_dir()


def test_consume_install_request_atomic_claim_preserves_concurrent_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    req_path = state_dir / updater.INSTALL_NOW_FILENAME
    first = "a" * 40
    second = "b" * 40
    req_path.write_text(first + "\n", encoding="utf-8")

    real_rename = os.rename
    injected = False

    def race_rename(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        nonlocal injected
        real_rename(src, dst)
        if not injected and Path(src) == req_path:
            injected = True
            # A second click lands right after the claim rename and before read/unlink.
            req_path.write_text(second + "\n", encoding="utf-8")

    monkeypatch.setattr(os, "rename", race_rename)
    assert updater._consume_install_request(state_dir) == first
    assert req_path.is_file()
    assert updater._consume_install_request(state_dir) == second
    assert not req_path.exists()
    assert not any(
        p.name.startswith(updater.INSTALL_NOW_CLAIMED_PREFIX) for p in state_dir.iterdir()
    )


def test_consume_install_request_recovers_stale_claimed_file(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    victim = tmp_path / "victim"
    victim.write_text("keep", encoding="utf-8")

    stale = state_dir / f"{updater.INSTALL_NOW_CLAIMED_PREFIX}12345.1"
    stale.write_text("c" * 40 + "\n", encoding="utf-8")
    os.utime(stale, (1000, 1000))
    assert updater._consume_install_request(state_dir) == "c" * 40
    assert not stale.exists()

    # Older stale claimed file yields to newer live request, and both are cleaned up.
    older = state_dir / f"{updater.INSTALL_NOW_CLAIMED_PREFIX}12345.2"
    older.write_text("d" * 40 + "\n", encoding="utf-8")
    os.utime(older, (1000, 1000))
    live = state_dir / updater.INSTALL_NOW_FILENAME
    live.write_text("e" * 40 + "\n", encoding="utf-8")
    assert updater._consume_install_request(state_dir) == "e" * 40
    assert not older.exists()
    assert not live.exists()

    # Symlinked claimed file is removed without touching its target.
    sym = state_dir / f"{updater.INSTALL_NOW_CLAIMED_PREFIX}12345.3"
    sym.symlink_to(victim)
    assert updater._consume_install_request(state_dir) is None
    assert not sym.exists() and not sym.is_symlink()
    assert victim.read_text(encoding="utf-8") == "keep"


# -- sixth review regression tests ----------------------------------------


@pytest.mark.parametrize("verify_rc", [124, 127])
@pytest.mark.parametrize("with_backup", [True, False])
def test_signature_timeout_or_missing_codesign_leaves_app_and_pending_untouched(
    mac: Harness, verify_rc: int, with_backup: bool
) -> None:
    head1 = mac.publish()
    backup_dir: Path | None = None
    backup_app: Path | None = None
    if with_backup:
        backup_dir = mac.support / "install-backups" / "DeskAgent-1"
        backup_app = backup_dir / "DeskAgent.app"
        backup_dir.mkdir(parents=True)
        shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head1[:12], b"healthy " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head1, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = "5555"
    mac.publish()  # head2 exists, must not be installed while verify is unknown
    codesign_calls = 0

    def flaky_codesign(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        nonlocal codesign_calls
        if list(cmd) == ["codesign", "--verify", "--deep", "--strict", str(mac.app)]:
            codesign_calls += 1
            return updater.CommandResult(verify_rc, "", "timed out or missing")
        return mac.run(cmd, cwd, env, timeout)

    first = updater.run_update(mac.config(runner=flaky_codesign))
    assert (first["state"], first["last_error"]) == ("failed", "install_interrupted")
    assert first["next_retry_at"] is not None
    assert pending.exists()
    assert mac.installed_revision() == head1[:12]
    assert _app_can_start(mac.app)
    assert not any(args[0] == "kill" for args, _ in mac.calls)
    if backup_app is not None:
        assert backup_app.is_dir()
    assert mac.builds() == [] and mac.installs() == []
    assert codesign_calls == 1

    # Inside backoff window: do not re-run codesign, kill, or install head2.
    mac.now += 60
    second = updater.run_update(mac.config(runner=flaky_codesign))
    assert second["next_retry_at"] == first["next_retry_at"]
    assert codesign_calls == 1
    assert mac.builds() == [] and mac.installs() == []


def test_rollback_keeps_displaced_app_until_restored_survives_and_avoids_swap_loop(
    mac: Harness,
) -> None:
    head1 = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head1[:12], b"bad-new " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head1, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None

    def fail_for_head1_and_base(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        if cmd[0] == "open" and mac.installed_revision() in (head1[:12], mac.base[:12]):
            return updater.CommandResult(1, "", "")
        return mac.run(cmd, cwd, env, timeout)

    # Cycle 1: head1 fails -> moved aside to DeskAgent-displaced-*, base moved in
    # and fails -> head1 is kept and named as backup_app with tried_both=True.
    first = updater.run_update(mac.config(runner=fail_for_head1_and_base))
    assert (first["state"], first["last_error"]) == ("failed", "install_failed")
    assert first["next_retry_at"] is not None
    assert mac.installed_revision() == mac.base[:12]
    assert not backup_dir.exists()
    assert pending.exists()
    record = json.loads(pending.read_text(encoding="utf-8"))
    assert record["tried_both"] is True
    displaced_path = Path(record["backup_app"])
    assert displaced_path.is_dir()
    assert updater.read_bundle_revision(displaced_path) == head1[:12]
    assert mac.builds() == [] and mac.installs() == []

    # Cycle 2 (after backoff, no newer release): must NOT swap back to head1.
    mac.now += 900
    second = updater.run_update(mac.config(runner=fail_for_head1_and_base))
    assert (second["state"], second["last_error"]) == ("failed", "install_interrupted")
    assert second["next_retry_at"] is not None
    assert mac.installed_revision() == mac.base[:12]
    assert displaced_path.is_dir()
    assert updater.read_bundle_revision(displaced_path) == head1[:12]
    assert mac.builds() == [] and mac.installs() == []

    # Cycle 3 (newer release head2 starts fine): builds and installs head2.
    head2 = mac.publish()
    third = updater.run_update(mac.config(runner=fail_for_head1_and_base))
    assert third["state"] == "up_to_date"
    assert third["installed"] == head2[:12]
    assert mac.installed_revision() == head2[:12]
    assert not pending.exists()


@pytest.mark.parametrize("interrupt_at", ["write_1", "rename_1", "write_2", "rename_2", "write_3"])
def test_rollback_interrupted_at_every_step_preserves_startable_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt_at: str
) -> None:
    mac = Harness(tmp_path)
    head = mac.publish()
    backup_root = mac.support / "install-backups"
    backup_dir = backup_root / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head[:12], b"new " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None
    mac.open_returncode = 1

    real_write = updater._write_pending_install
    real_move = os.rename
    write_count = 0
    move_count = 0

    class _SimulatedCrash(BaseException):
        pass

    def crash_write(*args: Any, **kwargs: Any) -> None:
        nonlocal write_count
        real_write(*args, **kwargs)
        write_count += 1
        if (
            (interrupt_at == "write_1" and write_count == 1)
            or (interrupt_at == "write_2" and write_count == 2)
            or (interrupt_at == "write_3" and write_count == 3)
        ):
            raise _SimulatedCrash(interrupt_at)

    def crash_move(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal move_count
        res = real_move(src, dst, *args, **kwargs)
        move_count += 1
        if (interrupt_at == "rename_1" and move_count == 1) or (
            interrupt_at == "rename_2" and move_count == 2
        ):
            raise _SimulatedCrash(interrupt_at)
        return res

    monkeypatch.setattr(updater, "_write_pending_install", crash_write)
    monkeypatch.setattr(os, "rename", crash_move)

    with pytest.raises(_SimulatedCrash):
        updater._restore_backup_app(
            mac.config(),
            pending,
            backup_app,
            backup_dir,
            mac.base,
            mac.run,
            backup_root=backup_root,
            failed_target_rev=head,
        )

    monkeypatch.setattr(updater, "_write_pending_install", real_write)
    monkeypatch.setattr(os, "rename", real_move)

    def assert_copy_invariant() -> None:
        assert _app_can_start(mac.app) or _pending_has_usable_backup(pending), interrupt_at

    # Immediately after crash: startable copy exists and every directory under
    # install-backups is named in pending-install.json.
    assert_copy_invariant()
    record = json.loads(pending.read_text(encoding="utf-8"))
    named_dirs = {
        Path(record[k]).resolve() for k in ("backup_dir", "displaced_dir") if record.get(k)
    }
    actual_dirs = {p.resolve() for p in backup_root.iterdir() if p.is_dir()}
    assert actual_dirs.issubset(named_dirs), (interrupt_at, actual_dirs, named_dirs)

    # Next cycle while launch still fails: invariant holds.
    mac.update()
    assert_copy_invariant()

    # Once launch works: app in place can start, pending cleared, displaced cleaned up.
    mac.open_returncode = 0
    mac.now += 900
    final = mac.update()
    assert final["state"] != "blocked"
    assert _app_can_start(mac.app)
    assert not pending.exists()
    leftover_displaced = [
        p for p in backup_root.iterdir() if p.name.startswith("DeskAgent-displaced-")
    ]
    assert leftover_displaced == []


def test_truncated_xml_plist_in_backup_and_app_does_not_crash_updater(mac: Harness) -> None:
    truncated = b'<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>DeskAgent'
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    _make_app(backup_app, mac.base[:12], b"backup " + SPEECH)
    (backup_app / "Contents" / "Info.plist").write_bytes(truncated)

    assert updater.read_bundle_revision(backup_app) is None
    assert updater._is_bundle_startable(backup_app) is False

    # _is_screen_unlocked must also handle truncated XML without raising ExpatError.
    def truncated_ioreg(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        return updater.CommandResult(0, truncated.decode("utf-8"), "")

    assert updater._is_screen_unlocked(truncated_ioreg) is False

    # Pending record pointing to the damaged backup must not crash; backup stays on disk.
    head1 = mac.publish()
    _make_app(mac.app, head1[:12], b"broken " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head1, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None
    mac.open_returncode = 1
    first = mac.update()
    assert (first["state"], first["last_error"]) == ("failed", "install_interrupted")
    assert first["next_retry_at"] is not None
    assert backup_app.is_dir()
    assert (backup_app / "Contents" / "Info.plist").read_bytes() == truncated
    assert pending.exists()

    # Because backup is unusable, a newer release can repair the unlaunchable app.
    mac.open_returncode = 0
    head2 = mac.publish()
    second = mac.update()
    assert second["state"] == "up_to_date"
    assert second["installed"] == head2[:12]
    assert backup_app.is_dir()


def test_bundle_check_runs_before_pid_survival_and_exit_during_check_restores_backup(
    mac: Harness,
) -> None:
    head = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head[:12], b"new " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = "5555"
    order: list[str] = []
    busy_check_done = False

    def exit_during_codesign(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        nonlocal busy_check_done
        if list(cmd[:3]) == ["pmset", "-g", "assertions"]:
            res = mac.run(cmd, cwd, env, timeout)
            busy_check_done = True
            return res
        if busy_check_done and list(cmd[:2]) == ["ps", "-axo"]:
            return mac.run(cmd, cwd, env, timeout)
        if list(cmd) == ["codesign", "--verify", "--deep", "--strict", str(mac.app)]:
            order.append("codesign")
            # Process dies while the signature check is running.
            mac.app_pid = None
            return updater.CommandResult(0, "", "")
        if busy_check_done and cmd[0] == "pgrep":
            order.append("pgrep")
        if cmd[0] == "open":
            order.append("open")
        return mac.run(cmd, cwd, env, timeout)

    # Make relaunch of head fail so only the restored backup can start.
    mac.open_fail_count = 1
    status = updater.run_update(mac.config(runner=exit_during_codesign))
    # order[0] is the pgrep from _is_prompt_or_worker_running right after pmset;
    # recovery must then run codesign strictly before the survival/launch pgrep.
    recovery_order = order[1:]
    assert recovery_order.index("codesign") < recovery_order.index("pgrep"), order
    assert status["state"] != "up_to_date"
    assert (status["state"], status["last_error"]) == ("failed", "install_failed")
    assert mac.installed_revision() == mac.base[:12]
    assert not pending.exists()


def test_unexpected_exception_in_recovery_reports_failed_with_next_retry(
    mac: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = mac.publish()
    pending = _write_pending(mac, phase="launching", target_rev=head)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(updater, "_recover_pending_install", boom)
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("failed", "install_interrupted")
    assert status["next_retry_at"] is not None
    assert "boom" in status["reason"]
    assert pending.exists()
    # Lock was released cleanly so the next call is not locked out.
    monkeypatch.undo()
    status2 = mac.update()
    assert status2.get("locked_out") is not True


def test_lasting_recovery_error_does_not_block_a_newer_release(
    mac: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    head1 = mac.publish()
    _make_app(mac.app, head1[:12], b"new " + SPEECH)
    pending = _write_pending(mac, phase="launching", target_rev=head1)
    real = updater._recover_pending_install

    def boom(*args: Any, **kwargs: Any) -> Any:
        if pending.exists():
            raise RuntimeError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr(updater, "_recover_pending_install", boom)
    for _ in range(3):
        assert mac.update()["state"] == "failed"
        assert mac.installs() == []
        mac.now += 7200

    head2 = mac.publish()
    status = mac.update()

    assert (status["state"], status["installed"]) == ("up_to_date", head2[:12])
    assert not pending.exists()


@pytest.mark.parametrize("starts", [True, False])
def test_backup_that_cannot_be_moved_leaves_the_app_in_place(
    mac: Harness, monkeypatch: pytest.MonkeyPatch, starts: bool
) -> None:
    head1 = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head1[:12], b"new " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head1, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None
    real_rename = os.rename

    def locked(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(src) == backup_app:
            raise PermissionError(1, "Operation not permitted")
        real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", locked)
    launches = 0

    def runner(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        nonlocal launches
        if cmd[0] == "open" and mac.installed_revision() == head1[:12]:
            launches += 1
            if launches == 1 or not starts:
                return updater.CommandResult(1, "", "")
        return mac.run(cmd, cwd, env, timeout)

    updater.run_update(mac.config(runner=runner))
    assert mac.installed_revision() == head1[:12]
    assert backup_app.is_dir()
    assert pending.exists() is not starts

    head2 = mac.publish()
    mac.now += 7200
    status = updater.run_update(mac.config(runner=runner))
    assert (status["state"], status["installed"]) == ("up_to_date", head2[:12])


@pytest.mark.parametrize("app_in_place", [True, False])
def test_backup_locked_in_finder_is_unlocked_and_restored(
    mac: Harness, monkeypatch: pytest.MonkeyPatch, app_in_place: bool
) -> None:
    head1 = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    if app_in_place:
        _make_app(mac.app, head1[:12], b"new " + SPEECH)
        (mac.app / "Contents" / "MacOS" / "DeskAgent").unlink()
    pending = _write_pending(
        mac, phase="swapping", target_rev=head1, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None
    real_rename = os.rename
    is_locked = True

    def rename(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if is_locked and Path(src) == backup_app:
            raise PermissionError(1, "Operation not permitted")
        real_rename(src, dst, *args, **kwargs)

    def runner(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        nonlocal is_locked
        if cmd[0] == "chflags":
            assert list(cmd) == ["chflags", "-h", "nouchg", str(backup_app), str(backup_dir)]
            is_locked = False
            return updater.CommandResult(0, "", "")
        return mac.run(cmd, cwd, env, timeout)

    monkeypatch.setattr(os, "rename", rename)
    updater.run_update(mac.config(runner=runner))
    assert mac.installed_revision() == mac.base[:12]
    assert _app_can_start(mac.app)
    assert not pending.exists()


def test_unlock_never_follows_a_linked_backup_folder(
    mac: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    elsewhere = mac.root / "elsewhere"
    _make_app(elsewhere / "DeskAgent-1" / "DeskAgent.app", mac.base[:12], b"old " + SPEECH)
    mac.support.mkdir(parents=True, exist_ok=True)
    (mac.support / "install-backups").symlink_to(elsewhere)
    backup_app = mac.support / "install-backups" / "DeskAgent-1" / "DeskAgent.app"

    def immovable(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "rename", immovable)
    with pytest.raises(PermissionError):
        updater._rename_unlocked(backup_app, mac.app, mac.run)
    assert not any(args[0] == "chflags" for args, _ in mac.calls)


def test_bundle_that_failed_verification_is_never_started_again(
    mac: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    head1 = mac.publish()
    backup_dir = mac.support / "install-backups" / "DeskAgent-1"
    backup_app = backup_dir / "DeskAgent.app"
    backup_dir.mkdir(parents=True)
    shutil.move(str(mac.app), str(backup_app))
    _make_app(mac.app, head1[:12], b"tampered " + SPEECH)
    pending = _write_pending(
        mac, phase="launching", target_rev=head1, backup_dir=backup_dir, backup_app=backup_app
    )
    mac.app_pid = None
    mac.codesign_verify_returncode = 1
    real_rename = os.rename

    def immovable(src: Any, dst: Any, *args: Any, **kwargs: Any) -> None:
        if Path(src) == backup_app:
            raise PermissionError(1, "Operation not permitted")
        real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", immovable)
    mac.update()
    assert not any(args[0] == "open" for args, _ in mac.calls)
    assert pending.exists() and backup_app.is_dir()
    assert any(args[0] == "chflags" for args, _ in mac.calls)
    assert mac.installed_revision() == head1[:12]


def test_lasting_signature_timeouts_do_not_block_a_newer_release(mac: Harness) -> None:
    head1 = mac.publish()
    _make_app(mac.app, head1[:12], b"new " + SPEECH)
    pending = _write_pending(mac, phase="launching", target_rev=head1)
    mac.app_pid = "5555"
    head2 = mac.publish()

    def slow_codesign(
        cmd: Sequence[str],
        cwd: Path | None,
        env: Mapping[str, str] | None,
        timeout: float,
    ) -> updater.CommandResult:
        if (
            list(cmd) == ["codesign", "--verify", "--deep", "--strict", str(mac.app)]
            and mac.installed_revision() == head1[:12]
        ):
            return updater.CommandResult(124, "", "timed out")
        return mac.run(cmd, cwd, env, timeout)

    for _ in range(2):
        assert updater.run_update(mac.config(runner=slow_codesign))["state"] == "failed"
        assert mac.installs() == []
        mac.now += 7200
    status = updater.run_update(mac.config(runner=slow_codesign))

    assert (status["state"], status["installed"]) == ("up_to_date", head2[:12])
    assert not pending.exists()


def test_only_unexpected_errors_in_a_row_open_the_way_for_a_newer_release(
    mac: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    head1 = mac.publish()
    _make_app(mac.app, head1[:12], b"new " + SPEECH)
    _write_pending(mac, phase="launching", target_rev=head1)
    mac.publish()
    (mac.state / "state.json").write_text(
        json.dumps({"recovery_attempts": 2, "recovery_unknown_attempts": 2}), encoding="utf-8"
    )

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(updater, "_recover_pending_install", boom)
    assert mac.update()["state"] == "failed"
    assert mac.installs() == []


def test_waiting_cycles_do_not_reset_the_error_streak(
    mac: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    head1 = mac.publish()
    _make_app(mac.app, head1[:12], b"new " + SPEECH)
    _write_pending(mac, phase="launching", target_rev=head1)
    real = updater._recover_pending_install

    def boom(*args: Any, **kwargs: Any) -> Any:
        state = json.loads((mac.state / "state.json").read_text()) if probes else {}
        if kwargs["now"] < (state.get("recovery_next_retry_at") or 0):
            return real(*args, **kwargs)
        probes.append(kwargs["now"])
        raise RuntimeError("boom")

    probes: list[float] = []
    monkeypatch.setattr(updater, "_recover_pending_install", boom)
    head2 = mac.publish()
    for _ in range(200):
        status = mac.update()
        if status["installed"] == head2[:12]:
            break
        mac.now += 300
    assert len(probes) == 3
    assert mac.installed_revision() == head2[:12]


def test_install_stops_when_app_and_backups_are_on_different_volumes(
    mac: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    mac.publish()
    real = updater._nearest_existing_dev

    def other_volume(path: Path) -> int | None:
        dev = real(path)
        return dev + 1 if dev is not None and path.name == "install-backups" else dev

    monkeypatch.setattr(updater, "_nearest_existing_dev", other_volume)
    status = mac.update()
    assert (status["state"], status["last_error"]) == ("blocked", "cross_volume")
    assert mac.installs() == []
    assert mac.installed_revision() == mac.base[:12]


@pytest.mark.parametrize("same", [True, False])
def test_dev_install_checks_volumes_before_moving_anything(mac: Harness, same: bool) -> None:
    stub_bin = _make_installer_stubs(mac)
    if not same:
        _write(
            stub_bin / "stat",
            b'#!/bin/sh\ncase "$*" in *support*|*Support*) echo 2;; *) echo 1;; esac\n',
            0o755,
        )
    built = mac.root / "built" / "DeskAgent.app"
    _make_app(built, "a" * 12, b"new " + SPEECH)
    backups = mac.root / "support-backups"
    backups.mkdir()
    done = subprocess.run(
        ["bash", str(REPO_ROOT / "packaging" / "macos" / "dev_install.sh")],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{stub_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "HOME": str(mac.root),
            "DESKAGENT_APP_DEST": str(mac.app),
            "DESKAGENT_BUILD_APP": str(built),
            "DESKAGENT_SUPPORT_DIR": str(mac.support),
            "DESKAGENT_STAGE_DIR": str(mac.root / "stage"),
            "DESKAGENT_BACKUP_DIR": str(backups),
            "DESKAGENT_PENDING_INSTALL_FILE": str(mac.root / "pending.json"),
            "DESKAGENT_TARGET_REV": "a" * 40,
            "DESKAGENT_DEV_SIGN": "adhoc",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    if same:
        assert "cross_volume" not in done.stderr
    else:
        assert done.returncode != 0 and "cross_volume" in done.stderr
        assert mac.installed_revision() == mac.base[:12]
        assert list(backups.iterdir()) == []


@pytest.mark.skipif(sys.platform != "darwin", reason="needs the macOS folder layout")
def test_standard_mac_folders_are_on_one_volume() -> None:
    home = updater._nearest_existing_dev(Path.home() / "Library" / "Application Support")
    assert home is not None
    assert updater._nearest_existing_dev(Path.home() / "Applications") == home
    assert updater._nearest_existing_dev(Path("/Applications")) == home
