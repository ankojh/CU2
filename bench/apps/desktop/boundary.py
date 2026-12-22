"""Shared desktop fixture boundary for Linux GTK/X11 and macOS AppKit (ticket 09).

Both backends expose the same private JSON state file and the same loopback
HTTP control API (``GET /state`` and ``POST /command``) with a random per-run
session secret and foreign-Host rejection. The native AppKit fixture owned by
ticket 09 implements this boundary on macOS 14+ Apple silicon.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...reset import sanitized_env, terminate_process_group

DESKTOP_PROTOCOL_VERSION = 1
REPO_ROOT = Path(__file__).resolve().parents[3]
GTK_APP_PATH = Path(__file__).resolve().parent / "gtk_app.py"

CONTROL_COMMANDS = (
    "observe",
    "focus_window",
    "search",
    "dismiss_modal",
    "select",
    "ack_cancel",
    "click_canvas",
    "set_note",
)


@dataclass(frozen=True)
class DesktopCapabilities:
    platform: str
    backend: str
    available: bool
    reason: str | None
    display: str | None

    @property
    def blocked(self) -> bool:
        return not self.available


class DesktopBlocked(RuntimeError):
    """The display stack or native fixture required for desktop cases is missing."""

    code = "UNAVAILABLE"


@dataclass
class DesktopLaunch:
    backend: str
    base_url: str
    port: int
    processes: list[subprocess.Popen[bytes]]
    display: str | None
    log_paths: list[Path]

    def teardown(self, deadline_s: float = 2.0) -> None:
        for proc in reversed(self.processes):
            terminate_process_group(proc, deadline_s)
        self.processes.clear()


def _run_gi_probe(interpreter: str) -> bool:
    code = (
        "import gi; gi.require_version('Gtk','3.0'); "
        "from gi.repository import Gtk, GLib, Gdk; print('ok')"
    )
    try:
        result = subprocess.run(
            [interpreter, "-c", code],
            capture_output=True,
            text=True,
            timeout=8,
            env=sanitized_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and "ok" in result.stdout


def find_gtk_python() -> str | None:
    candidates: list[str] = []
    env_python = os.environ.get("DESKAGENT_GTK_PYTHON")
    if env_python:
        candidates.append(env_python)
    candidates.extend([sys.executable, "/usr/bin/python3"])
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen or not Path(candidate).exists():
            continue
        seen.add(candidate)
        if _run_gi_probe(candidate):
            return candidate
    return None


def find_appkit_fixture() -> Path | None:
    env_path = os.environ.get("DESKAGENT_APPKIT_FIXTURE")
    candidates: list[Path] = []
    if env_path:
        candidates.append(Path(env_path))
    candidates.extend(
        [
            REPO_ROOT
            / "mac"
            / "Fixture"
            / "DeskAgentFixture.app"
            / "Contents"
            / "MacOS"
            / "DeskAgentFixture",
            REPO_ROOT / "mac" / "Fixture" / "run_fixture.sh",
        ]
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _macos_version_ok() -> tuple[bool, str]:
    if platform.system() != "Darwin":
        return False, "not running on macOS"
    if platform.machine() != "arm64":
        return False, f"AppKit fixture requires Apple silicon arm64, found {platform.machine()}"
    version = platform.mac_ver()[0] or "0.0"
    try:
        major = int(version.split(".")[0])
    except ValueError:
        major = 0
    if major < 14:
        return False, f"AppKit fixture requires macOS 14+, found {version}"
    return True, version


def probe_desktop() -> DesktopCapabilities:
    """Probe the current host for a usable desktop fixture display stack."""
    system = platform.system().lower()
    if system == "linux":
        xvfb = shutil.which("Xvfb")
        if xvfb is None:
            return DesktopCapabilities(
                platform="linux",
                backend="gtk-x11",
                available=False,
                reason="Xvfb is not installed; GTK fixture needs an isolated X11 display",
                display=None,
            )
        gtk_python = find_gtk_python()
        if gtk_python is None:
            return DesktopCapabilities(
                platform="linux",
                backend="gtk-x11",
                available=False,
                reason="PyGObject/GTK 3 is not available to Python; install python3-gi gir1.2-gtk-3.0",
                display=None,
            )
        return DesktopCapabilities(
            platform="linux",
            backend="gtk-x11",
            available=True,
            reason=None,
            display="Xvfb",
        )
    if system == "darwin":
        ok, detail = _macos_version_ok()
        if not ok:
            return DesktopCapabilities(
                platform="darwin",
                backend="appkit",
                available=False,
                reason=detail,
                display=None,
            )
        fixture = find_appkit_fixture()
        if fixture is None:
            return DesktopCapabilities(
                platform="darwin",
                backend="appkit",
                available=False,
                reason="native AppKit fixture from ticket 09 is not built",
                display=None,
            )
        return DesktopCapabilities(
            platform="darwin",
            backend="appkit",
            available=True,
            reason=None,
            display="AppKit",
        )
    return DesktopCapabilities(
        platform=system,
        backend="unsupported",
        available=False,
        reason=f"desktop fixture is not supported on {system}",
        display=None,
    )


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.chmod(temp, 0o600)
    temp.replace(path)


def _pick_display() -> tuple[int, str]:
    for number in range(90, 190):
        socket_path = Path(f"/tmp/.X11-unix/X{number}")
        lock_path = Path(f"/tmp/.X{number}-lock")
        if not socket_path.exists() and not lock_path.exists():
            return number, f":{number}"
    raise DesktopBlocked("no free isolated X11 display number is available")


def _wait_for_file(path: Path, timeout_s: float, proc: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return
        if proc.poll() is not None:
            raise DesktopBlocked(f"desktop fixture exited early with code {proc.returncode}")
        time.sleep(0.02)
    raise DesktopBlocked(f"desktop fixture did not become ready within {timeout_s}s")


def _cleanup_processes(processes: list[subprocess.Popen[bytes]], deadline_s: float = 1.0) -> None:
    for proc in reversed(processes):
        terminate_process_group(proc, deadline_s)
    processes.clear()


def launch_desktop_fixture(
    *,
    config: dict[str, Any],
    config_path: Path,
    private_root: Path,
    ready_file: Path,
    log_dir: Path,
    startup_timeout_s: float = 5.0,
    ready_timeout_s: float = 10.0,
) -> DesktopLaunch:
    """Start the platform desktop fixture as separate process(es).

    Any startup failure (Xvfb early exit, socket timeout, GTK spawn error, ready
    timeout or malformed ready metadata) terminates every process group already
    started before re-raising.
    """
    caps = probe_desktop()
    if not caps.available:
        raise DesktopBlocked(caps.reason or "desktop display stack is unavailable")
    _write_atomic(config_path, json.dumps(config, sort_keys=True, separators=(",", ":")) + "\n")
    processes: list[subprocess.Popen[bytes]] = []
    log_paths: list[Path] = []
    display: str | None = None
    try:
        if caps.backend == "gtk-x11":
            xvfb = shutil.which("Xvfb")
            gtk_python = find_gtk_python()
            if xvfb is None or gtk_python is None:  # pragma: no cover - probe race
                raise DesktopBlocked("GTK/Xvfb stack disappeared after probing")
            number, display = _pick_display()
            xvfb_log = log_dir / "xvfb.log"
            log_paths.append(xvfb_log)
            try:
                with xvfb_log.open("wb") as xvfb_out:
                    xvfb_proc = subprocess.Popen(
                        [
                            xvfb,
                            display,
                            "-screen",
                            "0",
                            "1280x800x24",
                            "-nolisten",
                            "tcp",
                        ],
                        stdin=subprocess.DEVNULL,
                        stdout=xvfb_out,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        env=sanitized_env({"HOME": str(private_root / "home")}),
                    )
            except OSError as exc:
                raise DesktopBlocked(f"failed to spawn Xvfb: {exc}") from exc
            processes.append(xvfb_proc)
            socket_path = Path(f"/tmp/.X11-unix/X{number}")
            deadline = time.monotonic() + max(0.0, startup_timeout_s)
            while time.monotonic() < deadline and not socket_path.exists():
                if xvfb_proc.poll() is not None:
                    raise DesktopBlocked("Xvfb exited before creating the X11 display")
                time.sleep(0.02)
            if not socket_path.exists():
                raise DesktopBlocked(
                    f"Xvfb did not create the isolated X11 display socket within {startup_timeout_s}s"
                )
            home_dir = private_root / "home"
            xdg_dir = private_root / "xdg"
            home_dir.mkdir(parents=True, exist_ok=True)
            xdg_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(xdg_dir, 0o700)
            app_log = log_dir / "gtk-fixture.log"
            log_paths.append(app_log)
            try:
                with app_log.open("wb") as app_out:
                    app_proc = subprocess.Popen(
                        [gtk_python, str(GTK_APP_PATH), "--config", str(config_path)],
                        stdin=subprocess.DEVNULL,
                        stdout=app_out,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        env=sanitized_env(
                            {
                                "DISPLAY": display,
                                "HOME": str(home_dir),
                                "XDG_RUNTIME_DIR": str(xdg_dir),
                            }
                        ),
                    )
            except OSError as exc:
                raise DesktopBlocked(f"failed to spawn GTK fixture: {exc}") from exc
            processes.append(app_proc)
            _wait_for_file(ready_file, ready_timeout_s, app_proc)
        else:
            fixture = find_appkit_fixture()
            if fixture is None:  # pragma: no cover - probe race
                raise DesktopBlocked("native AppKit fixture from ticket 09 is not available")
            app_log = log_dir / "appkit-fixture.log"
            log_paths.append(app_log)
            try:
                with app_log.open("wb") as app_out:
                    app_proc = subprocess.Popen(
                        [str(fixture), "--config", str(config_path)],
                        stdin=subprocess.DEVNULL,
                        stdout=app_out,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        env=sanitized_env({"HOME": str(private_root / "home")}),
                    )
            except OSError as exc:
                raise DesktopBlocked(f"failed to spawn AppKit fixture: {exc}") from exc
            processes.append(app_proc)
            _wait_for_file(ready_file, ready_timeout_s, app_proc)
        ready = json.loads(ready_file.read_text(encoding="utf-8"))
        port = int(ready["port"])
    except Exception:
        _cleanup_processes(processes)
        raise
    return DesktopLaunch(
        backend=caps.backend,
        base_url=f"http://127.0.0.1:{port}",
        port=port,
        processes=processes,
        display=display,
        log_paths=log_paths,
    )


def default_desktop_config(
    *,
    state_path: Path,
    ledger_path: Path,
    port_file: Path,
    ready_file: Path,
    session_secret: str,
    records: list[dict[str, Any]],
    sibling_records: list[dict[str, Any]],
    fault: str | None,
    target_id: int,
) -> dict[str, Any]:
    """Build the shared configuration consumed by GTK and AppKit backends."""
    return {
        "v": DESKTOP_PROTOCOL_VERSION,
        "state_path": str(state_path),
        "ledger_path": str(ledger_path),
        "port_file": str(port_file),
        "ready_file": str(ready_file),
        "session_secret": session_secret,
        "records": records,
        "sibling_records": sibling_records,
        "fault": fault,
        "target_id": target_id,
    }


def temp_root_base() -> Path:
    preferred = Path("/tmp/opencode")
    if preferred.is_dir():
        return preferred
    return Path(tempfile.gettempdir())
