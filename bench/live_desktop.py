"""Scoped live desktop fixture binding for guarded qualification.

A desktop live attempt may only target a window whose platform identity is
derived from the exact disposable fixture process that this attempt launched.
Mapping is deliberately closed: a missing, stale, unverifiable or ambiguous
window refuses before any CUA observation or input is delivered.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deskagent.drivers.desktop.platform import WindowInfo

FIXTURE_MAIN_TITLE = "Records — DeskAgent Fixture"
DEFAULT_DESKTOP_FIXTURE_OPT_IN_ENV = "DESKAGENT_LIVE_FIXTURE_DESKTOP"


class DesktopMappingError(RuntimeError):
    """The disposable desktop fixture could not be bound to one platform window."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class FixtureProcessIdentity:
    backend: str
    pid: int
    start_ticks: int | None
    alive: bool
    display: str | None
    display_server_name: str | None = None


@dataclass(frozen=True)
class DesktopWindowMapping:
    logical_window: str
    backend: str
    fixture_pid: int
    fixture_start_ticks: int | None
    window: WindowInfo

    @property
    def window_ref(self) -> str:
        return f"{self.window.pid}:{self.window.window_id}"


def proc_start_ticks(pid: int, *, proc_root: Path = Path("/proc")) -> int | None:
    if type(pid) is not int or pid <= 0:
        return None
    try:
        text = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    close = text.rfind(")")
    if close < 0:
        return None
    fields = text[close + 1 :].split()
    if len(fields) < 20:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def proc_alive(pid: int, *, proc_root: Path = Path("/proc")) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    ticks = proc_start_ticks(pid, proc_root=proc_root)
    if ticks is not None:
        return True
    return (proc_root / str(pid)).is_dir()


def fixture_process_identity(fixture: Any) -> FixtureProcessIdentity:
    """Read the exact fixture launcher's desktop app process identity."""
    launch = getattr(fixture, "_desktop_launch", None)
    if launch is None:
        raise DesktopMappingError(
            "desktop_fixture_missing", "no disposable desktop fixture process was launched"
        )
    backend = str(getattr(launch, "backend", ""))
    if backend not in ("gtk-x11", "appkit"):
        raise DesktopMappingError(
            "desktop_fixture_backend_unsupported", f"unsupported desktop backend: {backend!r}"
        )
    processes = list(getattr(launch, "processes", ()) or ())
    if not processes:
        raise DesktopMappingError(
            "desktop_fixture_process_missing", "desktop fixture has no live process"
        )
    app_process = processes[-1]
    pid = getattr(app_process, "pid", None)
    if type(pid) is not int or pid <= 0:
        raise DesktopMappingError(
            "desktop_fixture_process_invalid", "desktop fixture process id is invalid"
        )
    poll = getattr(app_process, "poll", None)
    alive = poll() is None if callable(poll) else False
    start_ticks = proc_start_ticks(pid) if backend == "gtk-x11" else None
    if alive and backend == "gtk-x11" and start_ticks is None:
        alive = False
    return FixtureProcessIdentity(
        backend=backend,
        pid=pid,
        start_ticks=start_ticks,
        alive=alive,
        display=getattr(launch, "display", None),
        display_server_name=getattr(launch, "display_server_name", None),
    )


def _title_matches(window: WindowInfo, expected_title: str) -> bool:
    return window.title == expected_title


def resolve_fixture_window_mapping(
    process: FixtureProcessIdentity,
    windows: tuple[WindowInfo, ...] | list[WindowInfo],
    *,
    expected_title: str = FIXTURE_MAIN_TITLE,
    logical_window: str = "main",
) -> DesktopWindowMapping:
    """Derive pid:window_id from the verified fixture pid and a unique title window."""
    if not process.alive:
        raise DesktopMappingError(
            "desktop_fixture_process_dead", "verified fixture desktop process is not alive"
        )
    same_pid = [window for window in windows if window.pid == process.pid]
    if process.start_ticks is not None:
        for window in same_pid:
            if window.pid_start_ticks and window.pid_start_ticks != process.start_ticks:
                raise DesktopMappingError(
                    "desktop_window_start_identity_mismatch",
                    "window pid start identity does not match the verified fixture process",
                )
    candidates = [window for window in same_pid if _title_matches(window, expected_title)]
    if not candidates:
        raise DesktopMappingError(
            "desktop_window_mapping_missing",
            f"no unique platform window for fixture {logical_window} was found",
        )
    if len(candidates) > 1:
        raise DesktopMappingError(
            "desktop_window_mapping_ambiguous",
            f"{len(candidates)} platform windows match fixture {logical_window}; refusing input",
        )
    candidate = candidates[0]
    if (
        process.start_ticks is not None
        and candidate.pid_start_ticks
        and candidate.pid_start_ticks != process.start_ticks
    ):
        raise DesktopMappingError(
            "desktop_window_start_identity_mismatch",
            "mapped window start time changed",
        )
    return DesktopWindowMapping(
        logical_window=logical_window,
        backend=process.backend,
        fixture_pid=process.pid,
        fixture_start_ticks=process.start_ticks,
        window=candidate,
    )


def verify_fixture_window_mapping(
    fixture: Any,
    probe: Any,
    mapping: DesktopWindowMapping,
    *,
    expected_title: str = FIXTURE_MAIN_TITLE,
) -> WindowInfo:
    """Freshly re-derive and compare the mapped window before observation/input."""
    process = fixture_process_identity(fixture)
    if not process.alive:
        raise DesktopMappingError(
            "desktop_fixture_process_dead", "verified fixture desktop process is not alive"
        )
    if process.backend != mapping.backend or process.pid != mapping.fixture_pid:
        raise DesktopMappingError(
            "desktop_fixture_process_changed", "fixture process identity changed after mapping"
        )
    if process.start_ticks != mapping.fixture_start_ticks:
        raise DesktopMappingError(
            "desktop_fixture_process_changed", "fixture process start identity changed"
        )
    lister = getattr(probe, "list_windows", None)
    if not callable(lister):
        raise DesktopMappingError(
            "desktop_window_enumeration_unavailable",
            "platform probe cannot enumerate windows to verify fixture mapping",
        )
    try:
        windows = tuple(lister())
    except Exception as exc:
        raise DesktopMappingError(
            "desktop_window_verification_failed",
            f"platform window enumeration failed: {type(exc).__name__}",
        ) from exc
    fresh = resolve_fixture_window_mapping(
        process,
        windows,
        expected_title=expected_title,
        logical_window=mapping.logical_window,
    )
    fresh_window = fresh.window
    if fresh_window.window_id != mapping.window.window_id:
        raise DesktopMappingError(
            "desktop_window_mapping_stale",
            "mapped window id changed; refusing stale fixture binding",
        )
    if not fresh_window.same_identity(mapping.window):
        raise DesktopMappingError(
            "desktop_window_mapping_stale",
            "mapped window identity or frame changed; refusing stale fixture binding",
        )
    return fresh_window


def display_socket_server_comm(
    display: str, *, proc_root: Path = Path("/proc"), socket_root: Path = Path("/tmp/.X11-unix")
) -> tuple[str | None, str | None]:
    """Return (server_comm, socket_inode) for a local X11 display, if discoverable."""
    match = re.fullmatch(r":(\d+)(?:\.\d+)?", str(display).strip())
    if match is None:
        return None, None
    number = int(match.group(1))
    socket_path = socket_root / f"X{number}"
    try:
        inode = str(socket_path.stat().st_ino)
    except OSError:
        return None, None
    if not proc_root.is_dir():
        return None, inode
    target = f"socket:[{inode}]"
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        fd_dir = entry / "fd"
        try:
            fds = list(fd_dir.iterdir())
        except (OSError, PermissionError):
            continue
        owned = False
        for fd in fds:
            try:
                if os.readlink(fd) == target:
                    owned = True
                    break
            except OSError:
                continue
        if not owned:
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            comm = ""
        return comm or None, inode
    return None, inode


def classify_desktop_display(
    *,
    platform_name: str,
    backend: str,
    display: str | None,
    allow_xvfb_simulation: bool = False,
    server_name: str | None = None,
) -> tuple[str, str | None]:
    """Classify physical qualification vs disposable Xvfb simulation.

    Returns (display_class, refusal_reason).  Xvfb never counts as physical
    qualification, and production live prerequisites refuse it unless the
    caller explicitly marks a simulation-only guard/integration run.
    """
    if platform_name == "macos":
        if backend != "appkit":
            return "unsupported", "live macOS desktop requires the native AppKit fixture backend"
        return "physical_appkit", None
    if platform_name != "linux" or backend != "gtk-x11":
        return "unsupported", "live Linux desktop requires the GTK X11 fixture backend"
    comm, inode = display_socket_server_comm(display or "")
    if inode is None:
        return "unknown", "X11 display socket is not locally verifiable"
    if server_name and server_name != "host-x11":
        server = server_name.lower()
    else:
        server = (comm or "").lower()
    if server in ("xvfb", "xephyr"):
        if allow_xvfb_simulation:
            return "xvfb_simulation", None
        return (
            "xvfb_simulation",
            "live_desktop_xvfb_simulation_not_physical_qualification: "
            "Xvfb is simulation-only and never qualifies physical X11 hardware",
        )
    if server:
        if any(marker in server for marker in ("xwayland", "wayland")):
            return (
                "unsupported",
                "Wayland/XWayland displays are outside the reviewed X11 desktop path",
            )
        return "physical_x11", None
    return (
        "unknown",
        "live_desktop_display_server_unverifiable: X11 display server owner could not be verified",
    )


def desktop_fixture_opt_in(env_value: str | None = None) -> bool:
    raw = os.environ.get(DEFAULT_DESKTOP_FIXTURE_OPT_IN_ENV) if env_value is None else env_value
    return raw == "1"
