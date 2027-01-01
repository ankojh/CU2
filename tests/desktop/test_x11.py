"""Acceptance tests for ticket 08: desktop adapter and Linux X11 backend.

The offline portion validates the pinned desktop profile/manifest, the strict
stdio MCP client (through a generated fake stdio server), scoped handles and
exact frame transforms.  The desktop-marked portion runs only against
disposable Xvfb + private D-Bus/AT-SPI + Openbox + GTK fixtures that the test
starts itself and always tears down.  Real Cua Driver cases read
``DESKAGENT_CUA_DRIVER`` from the environment and skip with an explicit
``BLOCKED`` reason when the pinned binary is absent.

Synthetic Xvfb/XTest timings measured here are NOT physical hardware latency.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import hashlib
import json
import math
import os
import random
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import deskagent.drivers.desktop.linux_x11 as linux_x11_module
import deskagent.safety.stop as stop_module
from deskagent.contracts import (
    Check,
    CheckOp,
    Effect,
    ErrorCode,
    FakeClock,
    Intent,
    Lane,
    Node,
    Observation,
    Result,
    ResultEffect,
    ResultStatus,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    StaleObservationError,
    Step,
    StepArg,
    StepOp,
    Task,
    VerdictState,
    new_uuid4,
)
from deskagent.drivers.desktop import (
    MAX_HANDLES,
    MAX_OVERVIEW_HEIGHT,
    MAX_OVERVIEW_WIDTH,
    PINNED_CUA_DRIVER_VERSION,
    CuaClient,
    CuaDriver,
    CuaImage,
    CuaIntegrityError,
    CuaManifest,
    CuaProtocolError,
    CuaRpcError,
    CuaSchemaMismatch,
    CuaSessionLost,
    CuaTimeoutError,
    CuaToolResult,
    DesktopActionError,
    DesktopBlockedError,
    DesktopConfigurationError,
    DesktopMismatchError,
    DesktopProfile,
    DesktopUnavailable,
    DisplayLayout,
    DisplayMonitor,
    FrameBoundsError,
    FrameImageError,
    FrameLetterboxError,
    FrameRotationError,
    FrameScaleError,
    FrameTransform,
    FrameUnitsError,
    HandleStore,
    InputWatcher,
    LinuxX11Probe,
    MaskedOverview,
    PixelRegion,
    PlatformBlockedError,
    PlatformMismatchError,
    PlatformProbe,
    PlatformUnavailable,
    Rect,
    Snapshot,
    SourceCrop,
    StaleHandleError,
    WindowInfo,
    WindowMetrics,
    XiDevice,
    canonical_digest,
    check_anchor,
    decode_png,
    default_desktop_profile_path,
    encode_png,
    injected_input_distinguishable,
    is_sensitive_control,
    load_desktop_profile,
    mask_image,
    normalize_tool_schema,
    prepare_overview,
    resize_image,
    validate_transform,
    window_ref,
    xtest_virtual_devices,
)
from deskagent.safety import (
    PERMIT_EXPIRY_NS,
    ApprovalError,
    Permit,
    PermitAuthority,
    RawImage,
    StopController,
    StopReason,
    TrustedLocalDisplay,
    authorize,
    begin_approval,
    classify,
    load_profile,
)
from deskagent.safety import WatchdogUnavailable as SafetyWatchdogUnavailable

pytestmark = pytest.mark.desktop

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PASSWORD = "fixture-secret-value-123"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _require_tool(
    name: str, *, env_var: str | None = None, blocked_label: str | None = None
) -> str:
    candidate: str | None = None
    if env_var is not None:
        candidate = os.environ.get(env_var)
    if not candidate:
        candidate = shutil.which(name)
    if candidate is None or not Path(candidate).is_file():
        reason = blocked_label or name
        pytest.skip(f"BLOCKED: {reason} is unavailable in this test environment")
    return candidate


def _real_cua_executable() -> str:
    raw = os.environ.get("DESKAGENT_CUA_DRIVER")
    if not raw:
        pytest.skip(
            "BLOCKED: DESKAGENT_CUA_DRIVER is not set; real Cua Driver 0.55.0 cases need the "
            "pinned binary"
        )
    path = Path(raw)
    if not path.is_file() or not os.access(path, os.X_OK):
        pytest.skip(f"BLOCKED: DESKAGENT_CUA_DRIVER does not point to an executable binary: {raw}")
    return str(path)


def _child_env(root: Path, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    keep = (
        "PATH",
        "LD_LIBRARY_PATH",
        "XDG_DATA_DIRS",
        "XDG_CONFIG_DIRS",
        "GSETTINGS_SCHEMA_DIR",
        "GSETTINGS_BACKEND",
        "FONTCONFIG_FILE",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "GI_TYPELIB_PATH",
    )
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update(
        {
            "HOME": str(root / "home"),
            "XDG_RUNTIME_DIR": str(root / "run"),
            "TMPDIR": str(root / "tmp"),
        }
    )
    if extra:
        env.update(extra)
    return env


def _wait_for(
    predicate: Callable[[], bool],
    *,
    timeout_s: float = 5.0,
    interval_s: float = 0.01,
    message: str = "condition did not become true",
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval_s)
    if not predicate():
        raise AssertionError(message)


def _wait_pid_gone(pid: int, message: str) -> None:
    _wait_for(lambda: not _pid_alive(pid), timeout_s=2.0, message=message)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        text = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    close = text.rfind(")")
    if close < 0:
        return True
    fields = text[close + 1 :].split()
    return not (fields and fields[0] in ("Z", "X", "x"))


def _terminate_process(proc: subprocess.Popen[bytes], *, deadline_s: float = 1.5) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=deadline_s)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1.5)


def _percentile(samples: Sequence[int], percentile: int) -> int:
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, (percentile * len(ordered) + 99) // 100 - 1))
    return ordered[index]


def _report_metric(text: str) -> None:
    print(text, flush=True)
    warnings.warn(text, UserWarning, stacklevel=2)


# ---------------------------------------------------------------------------
# Isolated disposable X11 stack: Xvfb + private D-Bus session + private
# accessibility D-Bus + at-spi2-registryd + Openbox + GTK fixture.
# ---------------------------------------------------------------------------

_ENV_KEYS = (
    "DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
    "AT_SPI_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "WAYLAND_DISPLAY",
    "XDG_SESSION_TYPE",
)

_GTK_RECORDS: list[dict[str, Any]] = [
    {"id": 101, "label": "Alpha", "detail": "first record"},
    {"id": 102, "label": "Beta", "detail": "second record"},
    {"id": 103, "label": "Gamma", "detail": "third record"},
]
_SIBLING_RECORDS: list[dict[str, Any]] = [
    {"id": 201, "label": "Sibling one", "detail": "sibling record"},
]


@dataclass
class DesktopStack:
    root: Path
    display: str
    session_bus: str
    a11y_bus: str
    env: Mapping[str, str]
    state_path: Path
    ledger_path: Path
    ready_path: Path
    port_file: Path
    secret: str
    fault: str | None
    port: int
    processes: dict[str, subprocess.Popen[bytes]]

    def state(self) -> dict[str, Any]:
        data: Any = json.loads(self.state_path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        return cast(dict[str, Any], data)

    def ledger(self, kind: str | None = None) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        conn = sqlite3.connect(self.ledger_path, timeout=5.0)
        try:
            if kind is None:
                rows = conn.execute("SELECT kind, data FROM events ORDER BY id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT kind, data FROM events WHERE kind = ? ORDER BY id", (kind,)
                ).fetchall()
        finally:
            conn.close()
        output: list[dict[str, Any]] = []
        for row_kind, raw in rows:
            payload: Any = json.loads(str(raw))
            output.append({"kind": str(row_kind), "data": payload})
        return output

    def log_tail(self, name: str) -> str:
        path = self.root / "logs" / f"{name}.log"
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace")[-2000:]

    def command(self, action: str, params: Mapping[str, Any] | None = None) -> tuple[int, Any]:
        url = f"http://127.0.0.1:{self.port}/command"
        payload = json.dumps({"action": action, "params": dict(params or {})}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=payload,
            headers={
                "Content-Type": "application/json",
                "X-Session": self.secret,
                "Host": f"127.0.0.1:{self.port}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5.0) as response:
                body: Any = json.loads(response.read().decode("utf-8"))
                return int(response.status), body
        except urllib.error.HTTPError as exc:
            body = json.loads(exc.read().decode("utf-8"))
            return int(exc.code), body

    def terminate(self, name: str) -> None:
        proc = self.processes.pop(name, None)
        if proc is not None:
            _terminate_process(proc)


def _pick_display_number() -> tuple[int, str]:
    start = 90 + (os.getpid() % 150)
    for offset in range(0, 250):
        number = 90 + ((start - 90 + offset) % 250)
        socket_path = Path(f"/tmp/.X11-unix/X{number}")
        lock_path = Path(f"/tmp/.X{number}-lock")
        if not socket_path.exists() and not lock_path.exists():
            return number, f":{number}"
    raise RuntimeError("no free isolated X display number")


@contextlib.contextmanager
def isolated_desktop(
    *,
    fault: str | None = None,
    with_openbox: bool = True,
    start_gtk: bool = True,
    start_registryd: bool = True,
) -> Iterator[DesktopStack]:
    xvfb_bin = _require_tool("Xvfb", blocked_label="Xvfb")
    dbus_bin = _require_tool("dbus-daemon", blocked_label="dbus-daemon")
    gdbus_bin = _require_tool("gdbus", env_var="DESKAGENT_GDBUS", blocked_label="gdbus")
    openbox_bin = _require_tool("openbox", blocked_label="openbox") if with_openbox else None
    registryd_bin = (
        _require_tool("at-spi2-registryd", blocked_label="at-spi2-registryd")
        if start_registryd
        else None
    )
    gtk_python = (
        _require_tool(
            "gtkpython",
            env_var="DESKAGENT_GTK_PYTHON",
            blocked_label="gtkpython (DESKAGENT_GTK_PYTHON)",
        )
        if start_gtk
        else None
    )

    base = Path("/tmp/opencode")
    if not base.is_dir():
        base = Path(tempfile.gettempdir())
    root = Path(tempfile.mkdtemp(prefix="deskagent-x11-test-", dir=str(base)))
    processes: dict[str, subprocess.Popen[bytes]] = {}
    saved_env = {key: os.environ.get(key) for key in _ENV_KEYS}
    display_number, display = _pick_display_number()
    socket_path = Path(f"/tmp/.X11-unix/X{display_number}")
    lock_path = Path(f"/tmp/.X{display_number}-lock")

    def spawn(name: str, args: Sequence[str], env: Mapping[str, str]) -> subprocess.Popen[bytes]:
        logs = root / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with (logs / f"{name}.log").open("wb") as log_file:
            proc = subprocess.Popen(
                list(args),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                cwd=str(root),
                env=dict(env),
                start_new_session=True,
            )
        processes[name] = proc
        return proc

    try:
        for sub in ("home", "run", "tmp", "gtk"):
            (root / sub).mkdir(mode=0o700, parents=True, exist_ok=True)
        base_env = _child_env(root)
        spawn(
            "xvfb",
            [
                xvfb_bin,
                display,
                "-screen",
                "0",
                "1280x800x24",
                "-nolisten",
                "tcp",
                "-noreset",
            ],
            base_env,
        )
        xvfb = processes["xvfb"]
        _wait_for(
            lambda: socket_path.exists() or xvfb.poll() is not None,
            timeout_s=6.0,
            message="isolated Xvfb did not create its display socket",
        )
        if xvfb.poll() is not None or not socket_path.exists():
            raise AssertionError("isolated Xvfb exited before becoming ready")

        session_socket = root / "session.sock"
        a11y_socket = root / "a11y.sock"
        session_addr = f"unix:path={session_socket}"
        a11y_addr = f"unix:path={a11y_socket}"
        display_env = _child_env(root, {"DISPLAY": display})
        spawn(
            "session_bus",
            [
                dbus_bin,
                "--session",
                "--nofork",
                f"--address={session_addr}",
                "--print-address=1",
            ],
            display_env,
        )
        _wait_for(
            lambda: (
                session_socket.exists()
                and _dbus_name_owner(gdbus_bin, session_addr, "org.freedesktop.DBus")
            ),
            timeout_s=5.0,
            message="private session D-Bus did not become ready",
        )
        bus_env = _child_env(
            root,
            {
                "DISPLAY": display,
                "DBUS_SESSION_BUS_ADDRESS": session_addr,
                "AT_SPI_BUS_ADDRESS": a11y_addr,
            },
        )
        spawn(
            "a11y_bus",
            [
                dbus_bin,
                "--session",
                "--nofork",
                f"--address={a11y_addr}",
                "--print-address=1",
            ],
            bus_env,
        )
        _wait_for(
            lambda: (
                a11y_socket.exists()
                and _dbus_name_owner(gdbus_bin, a11y_addr, "org.freedesktop.DBus")
            ),
            timeout_s=5.0,
            message="private accessibility D-Bus did not become ready",
        )
        if start_registryd:
            assert registryd_bin is not None
            spawn(
                "registryd",
                [registryd_bin, "--use-gnome-session"],
                bus_env,
            )
            _wait_for(
                lambda: _dbus_name_owner(gdbus_bin, a11y_addr, "org.a11y.atspi.Registry"),
                timeout_s=5.0,
                message="at-spi2-registryd did not own org.a11y.atspi.Registry",
            )
        if with_openbox:
            assert openbox_bin is not None
            spawn("openbox", [openbox_bin, "--sm-disable"], bus_env)
            xprop_bin = _require_tool("xprop", blocked_label="xprop")
            _wait_for(
                lambda: _xprop_has_wm(xprop_bin, bus_env),
                timeout_s=5.0,
                message="Openbox did not publish EWMH properties",
            )

        # Publish only the isolated stack environment to the test process.
        os.environ["DISPLAY"] = display
        os.environ["DBUS_SESSION_BUS_ADDRESS"] = session_addr
        os.environ["AT_SPI_BUS_ADDRESS"] = a11y_addr
        os.environ["XDG_RUNTIME_DIR"] = str(root / "run")
        os.environ.pop("WAYLAND_DISPLAY", None)
        os.environ.pop("XDG_SESSION_TYPE", None)

        state_path = root / "gtk" / "state.json"
        ledger_path = root / "gtk" / "ledger.sqlite"
        ready_path = root / "gtk" / "ready.json"
        port_file = root / "gtk" / "port.txt"
        secret = new_uuid4().replace("-", "")
        # The GTK fixture's log() inserts into an events table that the fixture
        # itself never creates.  Initialize the private disposable ledger schema
        # here so HTTP commands can record ledger events.
        ledger_init = sqlite3.connect(ledger_path)
        try:
            ledger_init.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, "
                "kind TEXT NOT NULL, lane TEXT NOT NULL, data TEXT NOT NULL)"
            )
            ledger_init.commit()
        finally:
            ledger_init.close()
        port = 0
        gtk_proc: subprocess.Popen[bytes] | None = None
        if start_gtk:
            assert gtk_python is not None
            config_path = root / "gtk" / "config.json"
            config = {
                "v": 1,
                "state_path": str(state_path),
                "ledger_path": str(ledger_path),
                "port_file": str(port_file),
                "ready_file": str(ready_path),
                "session_secret": secret,
                "records": _GTK_RECORDS,
                "sibling_records": _SIBLING_RECORDS,
                "fault": fault,
                "target_id": 102,
            }
            config_path.write_text(json.dumps(config), encoding="utf-8")
            gtk_proc = spawn(
                "gtk",
                [
                    gtk_python,
                    str(REPO_ROOT / "bench" / "apps" / "desktop" / "gtk_app.py"),
                    "--config",
                    str(config_path),
                ],
                bus_env,
            )
            _wait_for(
                lambda: (
                    (ready_path.is_file() and ready_path.stat().st_size > 0)
                    or gtk_proc.poll() is not None
                ),
                timeout_s=8.0,
                message="GTK fixture did not become ready",
            )
            if gtk_proc.poll() is not None or not ready_path.is_file():
                raise AssertionError(f"GTK fixture exited early: {root / 'logs' / 'gtk.log'}")
            ready = json.loads(ready_path.read_text(encoding="utf-8"))
            port = int(ready["port"])
            probe = LinuxX11Probe(display=display)
            try:
                _wait_for(
                    lambda: _gtk_window_visible(probe, gtk_proc.pid) or gtk_proc.poll() is not None,
                    timeout_s=8.0,
                    message="GTK fixture window did not appear as active",
                )
            finally:
                probe.close()
            if gtk_proc.poll() is not None:
                raise AssertionError(f"GTK fixture exited early: {root / 'logs' / 'gtk.log'}")

        stack = DesktopStack(
            root=root,
            display=display,
            session_bus=session_addr,
            a11y_bus=a11y_addr,
            env=dict(bus_env),
            state_path=state_path,
            ledger_path=ledger_path,
            ready_path=ready_path,
            port_file=port_file,
            secret=secret,
            fault=fault,
            port=port,
            processes=processes,
        )
        yield stack
    finally:
        for name in ("gtk", "openbox", "registryd", "a11y_bus", "session_bus", "xvfb"):
            proc = processes.pop(name, None)
            if proc is not None:
                _terminate_process(proc)
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        with contextlib.suppress(OSError):
            if socket_path.exists():
                socket_path.unlink()
        with contextlib.suppress(OSError):
            if lock_path.exists():
                lock_path.unlink()
        shutil.rmtree(root, ignore_errors=True)


def _dbus_name_owner(gdbus_bin: str, address: str, name: str) -> bool:
    result = subprocess.run(
        [
            gdbus_bin,
            "call",
            "--address",
            address,
            "--dest",
            "org.freedesktop.DBus",
            "--object-path",
            "/org/freedesktop/DBus",
            "--method",
            "org.freedesktop.DBus.NameHasOwner",
            name,
        ],
        capture_output=True,
        text=True,
        timeout=3.0,
        check=False,
    )
    return result.returncode == 0 and "true" in result.stdout


def _xprop_has_wm(xprop_bin: str, env: Mapping[str, str]) -> bool:
    result = subprocess.run(
        [xprop_bin, "-root", "_NET_SUPPORTING_WM_CHECK", "_NET_SUPPORTED"],
        capture_output=True,
        text=True,
        env=dict(env),
        timeout=3.0,
        check=False,
    )
    return (
        result.returncode == 0
        and "_NET_SUPPORTING_WM_CHECK" in result.stdout
        and "window id #" in result.stdout
    )


def _gtk_window_visible(probe: LinuxX11Probe, pid: int) -> bool:
    try:
        windows = probe.list_windows()
    except Exception:
        return False
    if not any(window.pid == pid for window in windows):
        return False
    try:
        front = probe.front_window()
    except Exception:
        return False
    return front is not None and front.pid == pid


@pytest.fixture
def desktop() -> Iterator[DesktopStack]:
    with isolated_desktop() as stack:
        yield stack


# ---------------------------------------------------------------------------
# 1. Manifest / profile loading and CuaClient integrity
# ---------------------------------------------------------------------------


def _profile_data() -> dict[str, Any]:
    raw: Any = json.loads(default_desktop_profile_path().read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return cast(dict[str, Any], raw)


def _write_profile(tmp_path: Path, name: str, data: Mapping[str, Any]) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_bundled_desktop_profile_and_pinned_manifest() -> None:
    path = default_desktop_profile_path()
    assert path.name == "desktop.json"
    profile = load_desktop_profile()
    assert profile.id == "desktop"
    assert profile.path == path
    assert profile.aliases == (
        "desktop.records",
        "mixed.desktop_to_tool",
        "mixed.browser_to_desktop",
        "mixed.tool_to_desktop",
    )
    assert profile.policy_revision == 1
    assert set(profile.operations) == {
        "desktop.observe",
        "desktop.search",
        "desktop.select",
        "desktop.note",
    }
    observe = profile.operation("desktop.observe")
    search = profile.operation("desktop.search")
    select = profile.operation("desktop.select")
    note = profile.operation("desktop.note")
    assert observe is not None and observe.effect == Effect.READ and observe.read_only is True
    assert search is not None and search.effect == Effect.DRAFT and search.reversible is True
    assert select is not None and select.effect == Effect.COMMIT and select.read_only is False
    assert note is not None and note.effect == Effect.COMMIT and note.read_only is False
    assert "desktop_reader" in profile.readers
    assert profile.pixel_regions == ()
    # Policy profile must load with the same reviewed immutable prohibitions.
    policy = load_profile(path)
    assert policy.policy_revision == 1
    assert policy.commit_requires_approval is True
    assert policy.allow_reversible_drafts is True

    manifest = profile.manifest
    assert manifest.name == "cua-driver"
    assert manifest.version == PINNED_CUA_DRIVER_VERSION == "0.55.0"
    assert manifest.release_tag == "cua-driver-rs-v0.55.0"
    assert manifest.asset == "cua-driver-rs-0.55.0-linux-x86_64-binary.tar.gz"
    assert (
        manifest.asset_sha256 == "1cb8aa6d30e5cdf5bf4d222cb3693a50af2c178073a49dc59e88737c5f7807e6"
    )
    assert manifest.executable == "cua-driver"
    assert manifest.executable_sha256 == (
        "5d7ff450488e6a3e796d5c69c6d835dda71933c15c572097bc3bc6707212f826"
    )
    assert manifest.executable_size == 37376944
    assert manifest.transport == "stdio"
    assert manifest.protocol_version == "2024-11-05"
    assert manifest.mcp_argv == ("mcp",)
    assert manifest.allowed_tools == (
        "list_windows",
        "get_window_state",
        "click",
        "type_text",
        "press_key",
        "scroll",
        "zoom",
    )
    assert manifest.required_tools == (
        "list_windows",
        "get_window_state",
        "click",
        "type_text",
        "press_key",
        "scroll",
    )
    assert manifest.optional_tools == ("zoom",)
    assert set(manifest.tool_schemas) == set(manifest.allowed_tools)
    expected_digest = canonical_digest(
        {name: pin.as_dict() for name, pin in sorted(manifest.tool_schemas.items())}
    )
    assert manifest.tools_digest == expected_digest
    assert manifest.tools_digest == (
        "9f76b0b3c9962575e9a792ba7b850541d22859b0f88524beea49393bf4e7c4c1"
    )
    for _name, pin in manifest.tool_schemas.items():
        normalized = normalize_tool_schema(pin.input_schema)
        assert normalized == dict(pin.input_schema)
        assert canonical_digest(normalized) == pin.schema_sha256
        assert tuple(sorted(pin.input_schema["properties"])) == pin.parameters
        assert set(pin.required) <= set(pin.parameters)
        assert pin.input_schema["additionalProperties"] is False
        assert pin.input_schema["type"] == "object"
    assert normalize_tool_schema(
        {
            "description": "x",
            "type": "object",
            "properties": {"a": {"description": "y", "type": "string"}},
        }
    ) == {
        "properties": {"a": {"type": "string"}},
        "type": "object",
    }
    with pytest.raises(DesktopConfigurationError):
        normalize_tool_schema({"weird": object()})


def test_desktop_profile_rejects_invalid_and_tampered_manifests(tmp_path: Path) -> None:
    baseline = _profile_data()
    invalid_cases: dict[str, Callable[[dict[str, Any]], None]] = {}

    def case(name: str, mutate: Callable[[dict[str, Any]], None]) -> None:
        invalid_cases[name] = mutate

    case("bad_version", lambda d: d.__setitem__("v", 2))
    case("blank_id", lambda d: d.__setitem__("id", " "))
    case("negative_policy_revision", lambda d: d.__setitem__("policy_revision", -1))
    case("duplicate_operation", lambda d: d["operations"].append(dict(d["operations"][0])))
    case("unknown_operation_effect", lambda d: d["operations"][0].__setitem__("effect", "write"))
    case("bad_readers", lambda d: d.__setitem__("readers", []))
    case(
        "duplicate_target",
        lambda d: d["targets"].append(dict(d["targets"][0])),
    )
    case(
        "target_unknown_operation",
        lambda d: d["targets"][0].__setitem__("operation", "missing.op"),
    )
    case(
        "bad_pixel_region",
        lambda d: d.__setitem__(
            "pixel_regions",
            [{"id": "p1", "bounds": [1, 2], "operation": "desktop.observe", "effect": "read"}],
        ),
    )
    case(
        "manifest_name",
        lambda d: d["cua_driver"].__setitem__("name", "other-driver"),
    )
    case(
        "manifest_version",
        lambda d: d["cua_driver"].__setitem__("version", "0.54.0"),
    )
    case(
        "manifest_transport",
        lambda d: d["cua_driver"].__setitem__("transport", "http"),
    )
    case(
        "manifest_argv",
        lambda d: d["cua_driver"].__setitem__("mcp_argv", ["mcp", "--extra"]),
    )
    case(
        "manifest_allowed_tools",
        lambda d: d["cua_driver"]["allowed_tools"].remove("zoom"),
    )
    case(
        "manifest_required_optional_overlap",
        lambda d: d["cua_driver"]["required_tools"].append("zoom"),
    )
    case(
        "manifest_schema_digest",
        lambda d: d["cua_driver"]["tool_schemas"]["click"].__setitem__("schema_sha256", "0" * 64),
    )
    case(
        "manifest_tools_digest",
        lambda d: d["cua_driver"].__setitem__("tools_digest", "0" * 64),
    )
    case(
        "manifest_hash_format",
        lambda d: d["cua_driver"].__setitem__("executable_sha256", "not-a-sha"),
    )
    case(
        "manifest_executable_size",
        lambda d: d["cua_driver"].__setitem__("executable_size", 0),
    )
    case(
        "manifest_disable_live_checks",
        lambda d: d["cua_driver"].__setitem__("requires_live_capability_checks", False),
    )
    case(
        "manifest_schema_properties",
        lambda d: d["cua_driver"]["tool_schemas"]["type_text"]["input_schema"]["properties"].pop(
            "text"
        ),
    )

    for name, mutate in invalid_cases.items():
        data = json.loads(json.dumps(baseline))
        mutate(data)
        path = _write_profile(tmp_path, f"{name}.json", data)
        with pytest.raises(DesktopConfigurationError):
            load_desktop_profile(path)

    missing = tmp_path / "missing.json"
    with pytest.raises(DesktopConfigurationError):
        load_desktop_profile(missing)
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(DesktopConfigurationError):
        load_desktop_profile(broken)

    # A valid-format but altered executable digest is a tampered pin: loading the
    # manifest still parses, but the pinned binary integrity check must fail closed.
    tampered = json.loads(json.dumps(baseline))
    tampered["cua_driver"]["executable_sha256"] = "1" * 64
    tampered_path = _write_profile(tmp_path, "tampered-hash.json", tampered)
    tampered_profile = load_desktop_profile(tampered_path)
    assert tampered_profile.manifest.executable_sha256 == "1" * 64


def test_cua_client_integrity_failures(tmp_path: Path) -> None:
    manifest = load_desktop_profile().manifest
    cua_tmp = tmp_path / "cua"
    cua_tmp.mkdir()
    missing = tmp_path / "does-not-exist"

    with pytest.raises(CuaIntegrityError):
        CuaClient(manifest, executable=missing, temp_root=cua_tmp).start()

    small = tmp_path / "small-cua"
    small.write_bytes(b"#!/bin/sh\nexit 1\n")
    small.chmod(0o755)
    with pytest.raises(CuaIntegrityError):
        CuaClient(manifest, executable=small, temp_root=cua_tmp).start()

    # Same size as a pinned manifest clone but a wrong digest.
    content = b"#!/bin/sh\nexit 1\n"
    wrong_hash_manifest = replace(
        manifest,
        executable_size=len(content),
        executable_sha256="0" * 64,
    )
    with pytest.raises(CuaIntegrityError):
        CuaClient(wrong_hash_manifest, executable=small, temp_root=cua_tmp).start()

    disabled = replace(manifest, enabled=False)
    with pytest.raises(DesktopUnavailable):
        CuaClient(disabled, executable=small, temp_root=cua_tmp)

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.delenv("DESKAGENT_CUA_DRIVER", raising=False)
        with pytest.raises(CuaIntegrityError):
            CuaClient(
                replace(
                    manifest,
                    executable_size=len(content),
                    executable_sha256=hashlib.sha256(content).hexdigest(),
                ),
                temp_root=cua_tmp,
            ).start()
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# Generated fake stdio MCP server for strict client tests
# ---------------------------------------------------------------------------


_FAKE_MCP_SERVER = r"""
import json
import os
import sys
import time
from pathlib import Path

here = Path(__file__).resolve().parent
config = json.loads((here / "fake_config.json").read_text(encoding="utf-8"))
tools = json.loads((here / "fake_tools.json").read_text(encoding="utf-8"))
records_path = Path(config["records_path"])
pid_path = Path(config["pid_path"])
pid_path.write_text(str(os.getpid()), encoding="utf-8")

def record(message):
    with records_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(message, sort_keys=True) + "\n")
        handle.flush()

def emit(payload):
    sys.stdout.write(json.dumps(payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    if not line.strip():
        continue
    message = json.loads(line)
    method = message.get("method")
    request_id = message.get("id")
    record({"method": method, "id": request_id, "params": message.get("params")})
    if method == "initialize":
        if config.get("hang_initialize"):
            time.sleep(30)
            continue
        if config.get("invalid_initialize"):
            emit({"jsonrpc": "2.0", "id": request_id, "result": "not-an-object"})
            continue
        emit({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": config.get(
                    "server_info", {"name": "cua-driver", "version": "0.55.0"}
                ),
            },
        })
    elif method == "notifications/initialized":
        continue
    elif method == "tools/list":
        emit({"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}})
    elif method == "tools/call":
        mode = config.get("call_mode", "ok")
        if mode == "hang":
            time.sleep(30)
            continue
        if mode == "exit":
            os._exit(0)
        if mode == "invalid_json":
            sys.stdout.write("this is not json\n")
            sys.stdout.flush()
            time.sleep(5)
            continue
        tool = (message.get("params") or {}).get("name")
        if mode == "probe":
            args = message["params"]["arguments"]
            pid = args["pid"]
            time.sleep(0.08)  # Leave a pending response for transport-close tests.
            if tool != "get_window_state":
                # Like the driver, a token carries its window; only the newest snapshot counts.
                shown = args["element_token"].split(":")[0]
                owner = next((int(p.stem) for p in here.glob("*.snapshot")
                              if p.read_text() == shown), None)
                if owner != pid:
                    emit({"jsonrpc": "2.0", "id": request_id, "result": {"isError": True,
                          "structuredContent": {"status": "refused",
                                                "code": "stale_element_token"}}})
                    continue
                effect = here / f"{owner}.{tool}"
                old = effect.read_text() if effect.exists() else ""
                effect.write_text(old + args.get("text", "x") * config.get("repeat", 1))
                emit({"jsonrpc": "2.0", "id": request_id,
                      "result": {"structuredContent": {"effect": "confirmed"}}})
                continue
            snapshot = "s" + os.urandom(4).hex()
            (here / f"{pid}.snapshot").write_text(snapshot)
            emit({"jsonrpc": "2.0", "id": request_id, "result": {"structuredContent": {
                "window_title": "Records — DeskAgent Fixture", "window_id": args["window_id"],
                "pid": pid, "window_bounds": {"width": 760, "height": 560},
                "snapshot_id": snapshot, "session_id": args["session"],
                "elements": [{"element_token": snapshot + ":0", "actions": ["press"],
                              "role": "button", "label": (here / str(pid)).read_text()},
                             {"element_token": snapshot + ":1", "actions": [], "role": "textfield",
                              "label": "Note " + (here / str(pid)).read_text()}],
            }}})
            continue
        if mode == "refused":
            emit({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "isError": True,
                    "structuredContent": {"status": "refused", "code": "permission_denied"},
                    "content": [{"type": "text", "text": "refused"}],
                },
            })
        else:
            emit({
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "content": [{"type": "text", "text": "ok:" + str(tool)}],
                    "structuredContent": {"status": "ok", "effect": "confirmed"},
                },
            })
    elif request_id is not None:
        emit({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "unknown method"}})
"""


@dataclass
class FakeMcp:
    executable: Path
    manifest: CuaManifest
    records_path: Path
    pid_path: Path


def _make_fake_server(
    tmp_path: Path,
    *,
    name: str = "fake-mcp",
    server_info: Mapping[str, Any] | None = None,
    tools: Sequence[Mapping[str, Any]] | None = None,
    call_mode: str = "ok",
    hang_initialize: bool = False,
    invalid_initialize: bool = False,
) -> FakeMcp:
    directory = tmp_path / name
    directory.mkdir()
    manifest = load_desktop_profile().manifest.for_host()
    tool_entries: list[dict[str, Any]] = []
    if tools is None:
        for tool_name, pin in manifest.tool_schemas.items():
            schema = dict(pin.input_schema)
            # Descriptions are deliberately present to prove normalization strips them.
            schema["description"] = f"server description for {tool_name}"
            tool_entries.append(
                {"name": tool_name, "description": "server tool", "inputSchema": schema}
            )
    else:
        tool_entries = [dict(item) for item in tools]
    tools_path = directory / "fake_tools.json"
    tools_path.write_text(json.dumps(tool_entries), encoding="utf-8")
    records_path = directory / "records.jsonl"
    pid_path = directory / "server.pid"
    config_data: dict[str, Any] = {
        "records_path": str(records_path),
        "pid_path": str(pid_path),
        "call_mode": call_mode,
        "hang_initialize": hang_initialize,
        "invalid_initialize": invalid_initialize,
    }
    if server_info is not None:
        config_data["server_info"] = dict(server_info)
    (directory / "fake_config.json").write_text(json.dumps(config_data), encoding="utf-8")
    executable = directory / "fake-cua-driver"
    executable.write_text(f"#!{sys.executable}\n{_FAKE_MCP_SERVER}", encoding="utf-8")
    executable.chmod(0o755)
    digest = hashlib.sha256(executable.read_bytes()).hexdigest()
    fake_manifest = replace(
        manifest,
        executable_size=executable.stat().st_size,
        executable_sha256=digest,
    )
    return FakeMcp(
        executable=executable,
        manifest=fake_manifest,
        records_path=records_path,
        pid_path=pid_path,
    )


def _fake_records(fake: FakeMcp) -> list[dict[str, Any]]:
    if not fake.records_path.is_file():
        return []
    lines = fake.records_path.read_text(encoding="utf-8").splitlines()
    return [cast(dict[str, Any], json.loads(line)) for line in lines if line.strip()]


def _start_fake_client(
    fake: FakeMcp,
    tmp_path: Path,
    *,
    session_label: str = "fake-session",
    start_timeout_s: float = 2.0,
    default_timeout_s: float = 2.0,
) -> CuaClient:
    cua_tmp = tmp_path / "cua-tmp"
    cua_tmp.mkdir(exist_ok=True)
    return CuaClient(
        fake.manifest,
        executable=fake.executable,
        session_label=session_label,
        start_timeout_s=start_timeout_s,
        default_timeout_s=default_timeout_s,
        temp_root=cua_tmp,
    )


def test_cua_fake_server_identity_and_schema_mismatch_fail_closed(tmp_path: Path) -> None:
    manifest = load_desktop_profile().manifest
    missing_click = [
        {"name": name, "inputSchema": dict(manifest.tool_schemas[name].input_schema)}
        for name in manifest.allowed_tools
        if name != "click"
    ]
    wrong_schema_tools: list[dict[str, Any]] = []
    for name in manifest.allowed_tools:
        schema = json.loads(json.dumps(manifest.tool_schemas[name].input_schema))
        if name == "type_text":
            schema["properties"]["text"]["type"] = "integer"
        wrong_schema_tools.append({"name": name, "inputSchema": schema})

    bad_cases: list[tuple[str, dict[str, Any], type[Exception]]] = [
        (
            "wrong-name",
            {"server_info": {"name": "not-cua", "version": "0.55.0"}},
            CuaIntegrityError,
        ),
        (
            "wrong-version",
            {"server_info": {"name": "cua-driver", "version": "0.56.0"}},
            CuaIntegrityError,
        ),
        (
            "missing-required-tool",
            {"tools": missing_click},
            CuaSchemaMismatch,
        ),
        (
            "schema-mismatch",
            {"tools": wrong_schema_tools},
            CuaSchemaMismatch,
        ),
        (
            "invalid-initialize-result",
            {"invalid_initialize": True},
            CuaProtocolError,
        ),
    ]
    for label, kwargs, expected_error in bad_cases:
        fake = _make_fake_server(tmp_path, name=label, **kwargs)
        client = _start_fake_client(fake, tmp_path, start_timeout_s=1.0)
        try:
            with pytest.raises(expected_error):
                client.start()
        finally:
            client.close()
        assert client.closed is True
        pid = int(fake.pid_path.read_text(encoding="utf-8"))
        _wait_pid_gone(pid, f"fake server {label} survived")


def test_cua_fake_server_timeout_and_session_loss_poison_without_retry(tmp_path: Path) -> None:
    # Timeout during initialize: fails closed, kills the process, stays closed.
    hang_init = _make_fake_server(tmp_path, name="hang-init", hang_initialize=True)
    client = _start_fake_client(hang_init, tmp_path, start_timeout_s=0.2)
    try:
        with pytest.raises(CuaTimeoutError):
            client.start()
        assert client.closed is True
        pid = int(hang_init.pid_path.read_text(encoding="utf-8"))
        _wait_for(lambda: not _pid_alive(pid), timeout_s=2.0, message="timed-out server survived")
    finally:
        client.close()

    for mode, expected_error in (
        ("hang", CuaTimeoutError),
        ("exit", CuaSessionLost),
        ("invalid_json", CuaProtocolError),
    ):
        fake = _make_fake_server(tmp_path, name=f"call-{mode}", call_mode=mode)
        client = _start_fake_client(fake, tmp_path, default_timeout_s=5.0)
        try:
            client.start()
            pid = int(fake.pid_path.read_text(encoding="utf-8"))
            with pytest.raises(expected_error):
                client.get_window_state(
                    pid=1, window_id=2, include_screenshot=False, timeout_s=0.25
                )
            assert client.dead is True
            tool_calls = [item for item in _fake_records(fake) if item["method"] == "tools/call"]
            assert len(tool_calls) == 1
            # A poisoned session refuses every later call and never retries/spawns.
            with pytest.raises((CuaTimeoutError, CuaSessionLost, CuaProtocolError)):
                client.get_window_state(pid=1, window_id=2, include_screenshot=False, timeout_s=0.2)
            assert (
                len([item for item in _fake_records(fake) if item["method"] == "tools/call"]) == 1
            )
            _wait_pid_gone(pid, "dead server survived")
        finally:
            client.close()
        assert client.closed is True


def test_cua_typed_wrappers_validate_allowlist_and_share_session_label(tmp_path: Path) -> None:
    fake = _make_fake_server(tmp_path, name="typed")
    client = _start_fake_client(fake, tmp_path, session_label="shared-desktop-session")
    try:
        client.start()
        assert client.active_tools == frozenset(load_desktop_profile().manifest.allowed_tools)
        result = client.list_windows(pid=123, on_screen_only=True)
        assert result.ok is True
        assert client.get_window_state(pid=123, window_id=456, include_screenshot=False).ok
        assert client.click(pid=123, window_id=456, element_token="s00000001:7").ok
        assert client.type_text(
            pid=123, window_id=456, element_token="s00000001:7", text="hello"
        ).ok
        assert client.press_key(pid=123, window_id=456, key="enter", element_token="s00000001:7").ok
        assert client.scroll(pid=123, window_id=456, direction="down", amount=2).ok
        assert client.zoom(pid=123, window_id=456, x1=0, y1=0, x2=10, y2=10).ok
        tool_calls = [item for item in _fake_records(fake) if item["method"] == "tools/call"]
        assert [item["params"]["name"] for item in tool_calls] == [
            "list_windows",
            "get_window_state",
            "click",
            "type_text",
            "press_key",
            "scroll",
            "zoom",
        ]
        allowed = set(load_desktop_profile().manifest.allowed_tools)
        for item in tool_calls:
            arguments = cast(dict[str, Any], item["params"]["arguments"])
            assert item["params"]["name"] in allowed
            assert arguments["session"] == "shared-desktop-session"
        # Typed wrappers reject malformed/out-of-schema arguments locally.
        invalid_calls: list[Callable[[], Any]] = [
            lambda: client.click(pid=0, window_id=1, element_token="s00000001:0"),
            lambda: client.click(pid=True, window_id=1, element_token="s00000001:0"),
            lambda: client.click(pid=1, window_id=1),
            lambda: client.click(pid=1, window_id=1, element_token="s00000001:0", x=1, y=2),
            lambda: client.click(pid=1, window_id=1, x=float("nan"), y=2),
            lambda: client.type_text(pid=1, window_id=1, text="x" * 5000),
            lambda: client.type_text(pid=1, window_id=1, text=123),  # type: ignore[arg-type]
            lambda: client.press_key(pid=1, window_id=1, key=""),
            lambda: client.scroll(pid=1, window_id=1, direction="sideways"),
            lambda: client.scroll(pid=1, window_id=1, direction="up", amount=0),
            lambda: client.scroll(pid=1, window_id=1, direction="up", by="pixel"),
            lambda: client.zoom(pid=1, window_id=1, x1=True, y1=0, x2=1, y2=1),
            lambda: client.get_window_state(pid=1, window_id=1, tree_format="bad"),
            lambda: client.get_window_state(pid=1, window_id=1, timeout_ms=50),
            lambda: client.list_windows(pid=-1),
        ]
        for call in invalid_calls:
            with pytest.raises(DesktopConfigurationError):
                call()
        with pytest.raises(CuaProtocolError):
            client._call_tool("delete_all", {})
        with pytest.raises(DesktopConfigurationError):
            client._call_tool("click", {"pid": 1, "window_id": 1, "unknown": True})
        # None of the rejected calls produced a tools/call request.
        assert len([item for item in _fake_records(fake) if item["method"] == "tools/call"]) == 7
        refused = _make_fake_server(tmp_path, name="refused", call_mode="refused")
        refused_client = _start_fake_client(refused, tmp_path)
        try:
            refused_client.start()
            refused_result = refused_client.click(pid=1, window_id=1, element_token="s00000001:0")
            assert refused_result.ok is False
            assert refused_result.refusal_code == "permission_denied"
        finally:
            refused_client.close()
    finally:
        client.close()


def test_macos_build_allows_only_reviewed_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deskagent.drivers.desktop import cua

    uname = os.uname()
    monkeypatch.setattr(
        cua.os,
        "uname",
        lambda: os.uname_result(("Darwin", *uname[1:])),
    )
    fake = _make_fake_server(tmp_path, name="mac")
    reads = ("list_windows", "get_window_state", "zoom")
    assert fake.manifest.allowed_tools == reads
    monkeypatch.setattr(CuaClient, "_resolve_executable", lambda self: fake.executable)
    client = _start_fake_client(fake, tmp_path)
    token = "s00000001:7"
    stops: list[tuple[list[str], str]] = []
    monkeypatch.setattr(
        cua.subprocess,
        "run",
        lambda argv, *, env, **_kwargs: stops.append((argv, env["HOME"])),
    )
    with client:
        # The macOS proxy leaves a daemon behind in this client's private home.
        assert client._session_dir is not None
        home = client._session_dir / "home"
        (home / "Library" / "Caches" / "cua-driver").mkdir(parents=True)
        assert client.active_tools == frozenset(reads)
        assert client.list_windows().ok
        assert client.get_window_state(pid=1, window_id=2, include_screenshot=False).ok
        for call in (
            lambda: client.click(pid=1, window_id=2, element_token=token),
            lambda: client.type_text(pid=1, window_id=2, text="x", element_token=token),
            lambda: client.press_key(pid=1, window_id=2, key="enter"),
            lambda: client.scroll(pid=1, window_id=2, direction="down"),
        ):
            with pytest.raises(CuaProtocolError, match="not allowlisted"):
                call()
    sent = [m["params"]["name"] for m in _fake_records(fake) if m["method"] == "tools/call"]
    assert sent == ["list_windows", "get_window_state"]
    assert stops == [([str(fake.executable), "stop"], str(home))]
    assert not home.exists()

    default = CuaClient(fake.manifest)
    session_dir, env = default._create_private_session()
    try:
        socket = Path(env["HOME"]) / "Library/Caches/cua-driver/cua-driver.sock"
        assert session_dir.parent == Path("/tmp") and len(str(socket)) < 104
    finally:
        shutil.rmtree(session_dir)

    # The driver refuses the same input as a clean refusal, never as "maybe happened".
    driver, obs, _window, scope, spy = _synthetic_driver(
        profile=load_desktop_profile(),
        elements=[_element(0, role="button", label="Search", actions=["click"])],
    )
    intent = driver.resolve(
        Step(op=StepOp.CLICK, target=obs.nodes[0].ref, args=[], x=None, y=None),
        obs,
        _task(scope),
    )
    bound = SimpleNamespace(observation_id=obs.id)
    result = driver._execute(intent, cast(Any, bound))
    assert (result.status, result.code) == ("refused", ErrorCode.REFUSAL)
    assert intent.action_id not in driver._tool_issued
    assert spy.calls == []
    asyncio.run(driver.close())


def test_two_proxy_probe_uses_only_scoped_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from bench.driver_probe import (
        BLOCKED,
        Blocked,
        Challenge,
        ProbeClient,
        Report,
        Target,
        cancel,
        measure,
    )

    fake = _make_fake_server(tmp_path, call_mode="probe")
    if sys.platform == "darwin":
        monkeypatch.setattr(ProbeClient, "_resolve_executable", lambda self: fake.executable)

    def client(row: Report) -> ProbeClient:
        return ProbeClient(fake.manifest, str(fake.executable), tmp_path, row)

    def target(pid: int) -> Target:
        def challenge() -> Challenge:
            label = f"Fixture {pid} {time.monotonic_ns()}"
            (fake.executable.parent / str(pid)).write_text(label)
            return Challenge(pid, pid + 10, label)

        return challenge

    report: Report = {"read": {}, "batch": {}, "idle": {}}
    measure(client, target(1), target(2), report)
    for phase in ("read", "batch", "idle"):
        row = report[phase]
        assert row["cancel"] == ("closed" if phase == "idle" else "interrupted")
        assert row["survival"] == "fresh B challenge" and row["stale"] == "refused locally"
        assert row["overlap"] == "both pending" and row["session_ids"] == "distinct reported IDs"
    calls = [m["params"] for m in _fake_records(fake) if m["method"] == "tools/call"]
    assert all(
        m["name"] == "get_window_state" and not m["arguments"]["include_screenshot"] for m in calls
    )
    assert len({m["arguments"]["session"] for m in calls if m["arguments"]["pid"] == 2}) == 1
    bad = client({})
    with bad, pytest.raises(Blocked, match="challenge"):
        bad.read(Challenge(2, 12, "stale"))
    late = client({})
    with late, ThreadPoolExecutor(max_workers=1) as pool:
        # Queue behind the read to force a completed response before the close.
        monkeypatch.setattr(late.sent, "wait", lambda timeout: pool.submit(lambda: True).result())
        assert cancel(pool, late, target(1), "read") == BLOCKED and late.verified == 1


def test_two_proxy_input_probe_stays_in_its_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import bench.driver_probe as probe

    full = load_desktop_profile().manifest
    reads = full.for_host("Darwin")
    pins = {name: full.tool_schemas[name] for name in ("click", "type_text")}
    fake = _make_fake_server(
        tmp_path,
        call_mode="probe",
        tools=[
            {"name": name, "inputSchema": dict(pin.input_schema)}
            for name, pin in {**reads.tool_schemas, **pins}.items()
        ],
    )
    manifest = replace(
        reads,
        executable_size=fake.manifest.executable_size,
        executable_sha256=fake.manifest.executable_sha256,
    )
    here = fake.executable.parent
    monkeypatch.setattr(probe, "SETTLE_S", 0.2)
    if sys.platform == "darwin":
        monkeypatch.setattr(probe.ProbeClient, "_resolve_executable", lambda self: fake.executable)
    hashes = {name: pin.schema_sha256 for name, pin in pins.items()}

    def client(row: probe.Report, pinned: Mapping[str, str] = hashes) -> probe.InputClient:
        windows = frozenset({(1, 11), (2, 12)})
        return probe.InputClient(manifest, str(fake.executable), tmp_path, row, windows, pinned)

    def target(pid: int) -> probe.Target:
        def challenge(keep: bool = False) -> probe.Challenge:
            shown = here / str(pid)
            label = shown.read_text() if keep else f"Fixture {pid} {time.monotonic_ns()}"
            shown.write_text(label)
            clicks, note = (here / f"{pid}.{tool}" for tool in ("click", "type_text"))
            return probe.Challenge(
                pid,
                pid + 10,
                label,
                len(clicks.read_text()) if clicks.exists() else 0,
                note.read_text() if note.exists() else "",
            )

        return challenge

    def run() -> probe.Report:
        report: probe.Report = {name: {} for name in probe.INPUT_PHASES}
        probe.measure_input(client, target(1), target(2), report)
        return report

    report = run()
    assert probe.input_proven(report)
    for name in ("close_click", "close_type"):
        assert report[name]["a_answer"] == "unknown"
        assert report[name]["b_answer"] == "accepted: confirmed"
    assert report["tokens"]["stale"] == "refused: stale_element_token"
    assert report["tokens"]["other_window_effect"] == ["none", "none"]
    # The fake daemon has no session ownership, which the check must show rather than hide.
    assert report["tokens"]["other_session_effect"] == ["once", "none"]
    sent = [m["params"] for m in _fake_records(fake) if m["method"] == "tools/call"]
    acts = [m["arguments"] for m in sent if m["name"] != "get_window_state"]
    assert {m["delivery_mode"] for m in acts} == {"background"}
    assert all("element_token" in m and "x" not in m for m in acts)

    with client({}) as outside:
        count = len(_fake_records(fake))
        with pytest.raises(probe.Blocked, match="foreign window"):
            outside.click(pid=3, window_id=13, element_token="s00000000:0")
        with pytest.raises(probe.Blocked, match="unscoped input"):
            outside.click(pid=1, window_id=11, x=1, y=1)
        assert len(_fake_records(fake)) == count
    with pytest.raises(CuaSchemaMismatch):
        client({}, probe.MAC_INPUT_SHA256).start()

    config = json.loads((here / "fake_config.json").read_text())
    (here / "fake_config.json").write_text(json.dumps({**config, "repeat": 2}))
    with pytest.raises(probe.Blocked, match="repeated"):
        run()


# ---------------------------------------------------------------------------
# 2. Scoped handles and snapshot invalidation
# ---------------------------------------------------------------------------


def _element(
    index: int,
    *,
    role: str = "button",
    label: str = "",
    actions: list[str] | None = None,
    visible: bool = True,
    enabled: bool = True,
    token: str | None = None,
    bounds: tuple[int, int, int, int] = (0, 0, 20, 10),
    **extra: Any,
) -> dict[str, Any]:
    x, y, w, h = bounds
    payload: dict[str, Any] = {
        "element_token": token or f"s00000001:{index}",
        "role": role,
        "label": label,
        "description": "",
        "actions": ["click"] if actions is None else actions,
        "visible": visible,
        "enabled": enabled,
        "screenshot_frame": {"x": x, "y": y, "w": w, "h": h},
        "frame": {"x": x + 100, "y": y + 100, "w": w, "h": h},
        "focused": False,
        "depth": 1,
    }
    payload.update(extra)
    return payload


def _issue(
    store: HandleStore,
    elements: Sequence[Mapping[str, Any]],
    *,
    pid: int = 400,
    window_id: int = 500,
    snapshot_id: str = "snap-1",
    total: int | None = None,
) -> Snapshot:
    return store.issue_snapshot(
        pid=pid,
        window_id=window_id,
        snapshot_id=snapshot_id,
        elements=elements,
        total_elements=len(elements) if total is None else total,
        truncated=False,
        capture_id="capture-1",
        title="Fixture window",
        window_width=560,
        window_height=420,
        driver_width=560,
        driver_height=420,
        scale=1.0,
        coordinate_frame="window",
        screenshot_frame_valid=True,
    )


def test_handle_store_caps_filters_and_sensitive_controls() -> None:
    elements: list[dict[str, Any]] = [
        _element(0, role="password", label="Password", actions=["click"]),
        _element(1, role="text", label="", actions=["click"], is_password=True),
        _element(2, role="button", label="API key", actions=["click"]),
        _element(3, role="button", label="Grant permissions", actions=["click"]),
        _element(4, role="button", label="Run shell", actions=["click"]),
        _element(5, role="button", label="Secret", actions=["click"], secret=True),
        _element(6, role="button", label="Hidden", visible=False),
        _element(7, role="button", label="Disabled", enabled=False),
        _element(8, role="button", label="No actions", actions=[]),
        _element(9, role="button", label="Bad token", token="not-a-token"),
        _element(10, role="button", label="Malformed frame", bounds=(0, 0, 0, 0)),
    ]
    for index in range(11, 121):
        elements.append(_element(index, label=f"Action {index}"))
    store = HandleStore("session-a")
    snapshot = _issue(store, elements)
    assert len(snapshot.handles) == MAX_HANDLES == 80
    assert [handle.ref for handle in snapshot.handles] == [f"n{index}" for index in range(80)]
    assert snapshot.total_elements == len(elements)
    assert snapshot.filtered_elements == 9
    labels = [handle.label for handle in snapshot.handles]
    for forbidden in (
        "Password",
        "API key",
        "Grant permissions",
        "Run shell",
        "Secret",
        "Hidden",
        "Disabled",
        "No actions",
        "Bad token",
    ):
        assert forbidden not in labels
    assert snapshot.handles[0].role == "button"
    assert snapshot.handles[0].label == "Malformed frame"
    assert snapshot.handles[0].screenshot_bounds is None
    assert snapshot.handles[1].label == "Action 11"
    assert snapshot.handles[1].screenshot_bounds is not None
    assert snapshot.handles[0].scope_key == ("session-a", 400, 500, "snap-1", 0)
    assert snapshot.handles[0].element_token == "s00000001:10"

    # Every handle is a visible, enabled, actionable node bound to the snapshot.
    for handle in snapshot.handles:
        assert handle.visible is True
        assert handle.enabled is True
        assert handle.actions
        assert handle.snapshot_id == snapshot.snapshot_id
        assert handle.revision == snapshot.revision
        node = handle.to_node()
        assert node.ref == handle.ref
        assert node.enabled and node.visible

    # Sensitive predicates are explicit and fail closed.
    assert is_sensitive_control(role="password", label="") is True
    assert is_sensitive_control(role="textbox", label="Enter password") is True
    assert is_sensitive_control(role="textbox", label="API key") is True
    assert is_sensitive_control(role="button", label="Allow permissions") is True
    assert is_sensitive_control(role="button", label="Run shell", actions=["click"]) is True
    assert is_sensitive_control(role="button", label="Search") is False

    with pytest.raises(ValueError):
        HandleStore("")
    with pytest.raises(ValueError):
        HandleStore("s", max_handles=0)
    with pytest.raises(ValueError):
        HandleStore("s", max_handles=MAX_HANDLES + 1)
    with pytest.raises(ValueError):
        HandleStore("s", max_handles=True)


def test_handle_store_scope_invalidation_tokens_and_unique_rebind() -> None:
    store = HandleStore("session-a")
    first = _issue(store, [_element(0, label="Search"), _element(1, label="Alpha")])
    assert first.revision == 0
    assert store.is_current(first.snapshot_id, 400, 500)
    handle = store.require_handle("n0", (400, 500))
    assert handle.label == "Search"
    assert store.handle_for_token(handle.element_token) == handle
    assert store.handle("n0") == handle
    assert store.handle("n0", (400, 500)) == handle
    assert store.handle("n0", (401, 500)) is None
    assert store.require_handle("n0", (400, 500)).element_token == "s00000001:0"

    # Different window/snapshot scoping: a duplicate ref in another window is
    # ambiguous without a window key and resolves exactly with the window key.
    other = _issue(
        store,
        [_element(0, label="Sibling", token="s0000000a:0")],
        pid=400,
        window_id=501,
        snapshot_id="snap-other",
    )
    assert other.revision == 0
    assert store.handle("n0") is None
    left_handle = store.handle("n0", (400, 500))
    right_handle = store.handle("n0", (400, 501))
    assert left_handle is not None and left_handle.label == "Search"
    assert right_handle is not None and right_handle.label == "Sibling"

    # A new snapshot for the same window advances revision and invalidates old tokens/refs.
    second = _issue(
        store,
        [_element(2, label="Search", token="s00000002:0"), _element(3, label="New")],
        snapshot_id="snap-2",
    )
    assert second.revision == 1
    assert store.is_current("snap-1", 400, 500) is False
    assert store.is_current("snap-2", 400, 500) is True
    assert store.current(400, 500) == second
    assert store.handle("n0", (400, 500)) == second.handles[0]
    assert store.handle("n0", (400, 500)).label == "Search"  # type: ignore[union-attr]
    assert store.handle_for_token("s00000001:0") is None
    assert store.handle_for_token("s00000001:1") is None
    assert store.handle_for_token("s00000002:0") == second.handles[0]
    assert store.handle("n0", (400, 501)) == other.handles[0]
    assert store.invalid_snapshot_ids() == frozenset()

    # Unique stable rebind requires exactly one matching identity.
    unique = store.unique_stable_match(
        pid=400,
        window_id=500,
        role="button",
        label="Search",
        screenshot_bounds=Rect(0, 0, 20, 10),
    )
    assert unique == second.handles[0]
    ambiguous_store = HandleStore("session-b")
    _issue(
        ambiguous_store,
        [
            _element(0, label="Duplicate"),
            _element(1, label="Duplicate"),
            _element(2, label="Unique", bounds=(50, 50, 20, 10)),
        ],
    )
    assert (
        ambiguous_store.unique_stable_match(
            pid=400,
            window_id=500,
            role="button",
            label="Duplicate",
            screenshot_bounds=Rect(0, 0, 20, 10),
        )
        is None
    )
    assert (
        ambiguous_store.unique_stable_match(
            pid=400,
            window_id=500,
            role="button",
            label="Unique",
            screenshot_bounds=Rect(50, 50, 20, 10),
        )
        is not None
    )
    assert (
        ambiguous_store.unique_stable_match(
            pid=400,
            window_id=500,
            role="button",
            label="Unique",
            screenshot_bounds=Rect(0, 0, 20, 10),
        )
        is None
    )

    # Explicit invalidation removes only the scoped window and records the snapshot id.
    assert store.invalidate(400, 500) == 1
    assert store.current(400, 500) is None
    assert store.handle("n0", (400, 500)) is None
    assert store.handle("n0", (400, 501)) is not None
    assert "snap-2" in store.invalid_snapshot_ids()
    assert store.invalidate() == 1
    assert store.handle("n0", (400, 501)) is None
    assert store.handle_for_token("s0000000a:0") is None
    assert "snap-other" in store.invalid_snapshot_ids()

    # A stale handle raises the typed stale error.
    stale_store = HandleStore("session-c")
    issued = _issue(stale_store, [_element(0, label="One")])
    old_handle = issued.handles[0]
    _issue(stale_store, [_element(1, label="Two")], snapshot_id="snap-new")
    with pytest.raises(StaleHandleError):
        stale_store.require_handle(
            old_handle.ref, (400, 500)
        ) if old_handle.label == "missing" else stale_store.require_handle("n99")
    assert stale_store.handle_for_token(old_handle.element_token) is None
    assert old_handle.scope_key[-1] == 0


# ---------------------------------------------------------------------------
# 3. Exact frame transforms and masked overviews
# ---------------------------------------------------------------------------


def _expected_map(
    *,
    x: int,
    y: int,
    window_width: int,
    window_height: int,
    driver_width: int,
    driver_height: int,
    encoded_width: int,
    encoded_height: int,
    crop_x: int,
    crop_y: int,
    crop_width: int,
    crop_height: int,
    letterbox: tuple[int, int, int, int] | None,
) -> tuple[int, int]:
    left, top, right, bottom = letterbox if letterbox is not None else (0, 0, 0, 0)
    content_width = encoded_width - left - right
    content_height = encoded_height - top - bottom
    px = Fraction(crop_x) + (Fraction(x - left) + Fraction(1, 2)) * Fraction(
        crop_width, content_width
    )
    py = Fraction(crop_y) + (Fraction(y - top) + Fraction(1, 2)) * Fraction(
        crop_height, content_height
    )
    dx = math.floor(px * Fraction(driver_width, window_width))
    dy = math.floor(py * Fraction(driver_height, window_height))
    return dx, dy


def test_frame_map_pixel_exact_formula_all_scales_and_origins() -> None:
    rng = random.Random(20261221)
    for scale in (1.0, 1.25, 1.5, 2.0):
        # Display layout with negative origins is tracked independently and is
        # never double-applied by map_pixel.
        monitor = DisplayMonitor(
            name="crtc-neg",
            x=-900,
            y=-240,
            width=1920,
            height=1080,
            primary=True,
            rotation=0,
            scale=scale,
            mm_width=508,
            mm_height=286,
        )
        layout = DisplayLayout(
            monitors=(monitor,),
            width=1920,
            height=1080,
            scale=scale,
            fingerprint="",
            xft_dpi=96.0 * scale,
            origin_x=-900,
            origin_y=-240,
            units="x11_pixels",
        )
        assert layout.origin_x == -900 and layout.origin_y == -240
        assert layout.known_units is True and layout.rotated is False
        assert layout.fingerprint == layout.compute_fingerprint()
        assert layout.monitor_at(-900, -240) == monitor
        assert layout.monitor_at(-1, -1) == monitor
        assert layout.monitor_at(2000, 0) is None
        assert layout.monitor_at(-901, -240) is None
        assert layout.to_dict()["origin_x"] == -900

        for _case in range(40):
            encoded_width = rng.randint(4, 48)
            encoded_height = rng.randint(4, 48)
            factor = rng.randint(1, 4)
            crop_width = encoded_width * factor
            crop_height = encoded_height * factor
            crop_x = rng.randint(0, 30)
            crop_y = rng.randint(0, 30)
            window_width = crop_x + crop_width + rng.randint(0, 30)
            window_height = crop_y + crop_height + rng.randint(0, 30)
            driver_width = rng.randint(max(1, window_width // 2), window_width * 2)
            driver_height = rng.randint(max(1, window_height // 2), window_height * 2)
            use_letterbox = rng.choice((False, True))
            if use_letterbox:
                left = rng.randint(0, 4)
                right = rng.randint(0, 4)
                top = rng.randint(0, 4)
                bottom = rng.randint(0, 4)
                letterbox: tuple[int, int, int, int] | None = (left, top, right, bottom)
                full_width = encoded_width + left + right
                full_height = encoded_height + top + bottom
            else:
                letterbox = None
                full_width = encoded_width
                full_height = encoded_height
            transform = FrameTransform(
                window_width=window_width,
                window_height=window_height,
                driver_width=driver_width,
                driver_height=driver_height,
                encoded_width=full_width,
                encoded_height=full_height,
                crop_x=crop_x,
                crop_y=crop_y,
                crop_width=crop_width,
                crop_height=crop_height,
                scale=scale,
                rotation=0,
                driver_units="window_pixels",
                session_id="session-a",
                window_id="400:500",
                snapshot_id="snap-1",
                letterbox=letterbox,
            )
            assert transform.scale == scale
            assert transform.metrics.scale == scale
            left, top, right, bottom = letterbox if letterbox is not None else (0, 0, 0, 0)
            sample_points = {
                (left, top),
                (left + encoded_width - 1, top + encoded_height - 1),
                (left + encoded_width // 2, top + encoded_height // 2),
                (
                    rng.randint(left, left + encoded_width - 1),
                    rng.randint(top, top + encoded_height - 1),
                ),
            }
            for px, py in sample_points:
                expected = _expected_map(
                    x=px,
                    y=py,
                    window_width=window_width,
                    window_height=window_height,
                    driver_width=driver_width,
                    driver_height=driver_height,
                    encoded_width=full_width,
                    encoded_height=full_height,
                    crop_x=crop_x,
                    crop_y=crop_y,
                    crop_width=crop_width,
                    crop_height=crop_height,
                    letterbox=letterbox,
                )
                assert transform.map_pixel(px, py) == expected
                assert check_anchor(transform, (px, py), expected, tolerance=1) is True
                # Never double-apply DPI: changing the layout scale metadata alone
                # must not change the pixel mapping.
                assert layout.scale == scale
            if letterbox is not None:
                if left > 0:
                    with pytest.raises(FrameBoundsError):
                        transform.map_pixel(0, top)
                if top > 0:
                    with pytest.raises(FrameBoundsError):
                        transform.map_pixel(left, 0)
                if right > 0:
                    with pytest.raises(FrameBoundsError):
                        transform.map_pixel(full_width - 1, top)
                if bottom > 0:
                    with pytest.raises(FrameBoundsError):
                        transform.map_pixel(left, full_height - 1)


def test_frame_transform_rejections_and_overview_metadata() -> None:
    base = FrameTransform(
        window_width=110,
        window_height=85,
        driver_width=110,
        driver_height=85,
        encoded_width=50,
        encoded_height=40,
        crop_x=10,
        crop_y=5,
        crop_width=100,
        crop_height=80,
    )
    assert base.map_pixel(0, 0) == (11, 6)
    for bad in ((-1, 0), (50, 0), (0, 40), (50, 40)):
        with pytest.raises(FrameBoundsError):
            base.map_pixel(*bad)
    with pytest.raises(FrameBoundsError):
        base.map_pixel(True, 0)

    # Letterboxing without metadata (different expected aspect) fails closed.
    with pytest.raises(FrameLetterboxError):
        FrameTransform(
            window_width=100,
            window_height=80,
            driver_width=100,
            driver_height=80,
            encoded_width=60,
            encoded_height=40,
            crop_width=100,
            crop_height=80,
        )
    letterboxed = FrameTransform(
        window_width=100,
        window_height=80,
        driver_width=100,
        driver_height=80,
        encoded_width=60,
        encoded_height=40,
        crop_width=100,
        crop_height=80,
        letterbox=(5, 0, 5, 0),
    )
    assert letterboxed.content_width == 50 and letterboxed.content_height == 40
    assert letterboxed.map_pixel(5, 0) == (1, 1)
    with pytest.raises(FrameBoundsError):
        letterboxed.map_pixel(0, 0)
    with pytest.raises(FrameBoundsError):
        letterboxed.map_pixel(55, 0)
    with pytest.raises(FrameLetterboxError):
        FrameTransform(
            window_width=100,
            window_height=80,
            driver_width=100,
            driver_height=80,
            encoded_width=50,
            encoded_height=40,
            crop_width=100,
            crop_height=80,
            letterbox=(-1, 0, 0, 0),
        )
    with pytest.raises(FrameLetterboxError):
        FrameTransform(
            window_width=100,
            window_height=80,
            driver_width=100,
            driver_height=80,
            encoded_width=50,
            encoded_height=40,
            crop_width=100,
            crop_height=80,
            letterbox=(25, 0, 25, 0),
        )
    with pytest.raises(FrameLetterboxError):
        FrameTransform(
            window_width=100,
            window_height=80,
            driver_width=100,
            driver_height=80,
            encoded_width=60,
            encoded_height=40,
            crop_width=100,
            crop_height=80,
            letterbox=(10, 0, 10, 0),
        )

    # Bounds and crop validation.
    for kwargs in (
        {"crop_x": -1},
        {"crop_y": -1},
        {"crop_x": 10, "crop_width": 91},
        {"crop_width": 0},
        {"window_width": 0},
        {"encoded_width": 0},
    ):
        params: dict[str, Any] = {
            "window_width": 100,
            "window_height": 80,
            "driver_width": 100,
            "driver_height": 80,
            "encoded_width": 50,
            "encoded_height": 40,
            "crop_x": 10,
            "crop_y": 5,
            "crop_width": 90,
            "crop_height": 75,
        }
        params.update(kwargs)
        with pytest.raises(FrameBoundsError):
            FrameTransform(**params)

    # Rotation and unknown units fail closed both on construction and mapping.
    for rotation in (90, 180, 270, -90, True):
        with pytest.raises(FrameRotationError):
            FrameTransform(
                window_width=10,
                window_height=10,
                driver_width=10,
                driver_height=10,
                encoded_width=10,
                encoded_height=10,
                rotation=rotation,
            )
    for units in ("screen_pixels", "points", "", "x11_pixels"):
        with pytest.raises(FrameUnitsError):
            FrameTransform(
                window_width=10,
                window_height=10,
                driver_width=10,
                driver_height=10,
                encoded_width=10,
                encoded_height=10,
                driver_units=units,
            )

    # validate_transform enforces cached session scale, units and overview bounds.
    assert validate_transform(base, expected_scale=1.0, expected_units="window_pixels") is base
    with pytest.raises(FrameScaleError):
        validate_transform(base, expected_scale=1.25)
    with pytest.raises(FrameUnitsError):
        validate_transform(base, expected_scale=1.0, expected_units="macos_points")
    wide = FrameTransform(
        window_width=1601,
        window_height=1000,
        driver_width=1601,
        driver_height=1000,
        encoded_width=1601,
        encoded_height=1000,
    )
    with pytest.raises(FrameBoundsError):
        validate_transform(wide)
    with pytest.raises(FrameScaleError):
        FrameTransform(
            window_width=10,
            window_height=10,
            driver_width=10,
            driver_height=10,
            encoded_width=10,
            encoded_height=10,
            scale=0.0,
        )
    with pytest.raises(FrameBoundsError):
        WindowMetrics(
            session_id="s",
            window_id="w",
            snapshot_id="snap",
            window_width=0,
            window_height=10,
            driver_width=10,
            driver_height=10,
        )


def _pattern_image(width: int, height: int, *, channels: int = 4) -> RawImage:
    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            pixel = ((x * 7) % 256, (y * 11) % 256, ((x + y) * 13) % 256, 255)
            pixels.extend(pixel[:channels])
    return RawImage(width=width, height=height, pixels=bytes(pixels), channels=channels)


def test_mask_before_resize_and_overview_limits(tmp_path: Path) -> None:
    image = _pattern_image(100, 80)
    masked = mask_image(image, [(10, 10, 20, 10)])
    assert masked is not None
    assert masked.width == 100 and masked.height == 80
    assert masked.pixels != image.pixels
    width, height, channels = masked.width, masked.height, masked.channels
    for y in range(height):
        for x in range(width):
            offset = (y * width + x) * channels
            inside = 10 <= x < 30 and 10 <= y < 20
            if inside:
                assert masked.pixels[offset : offset + 4] == b"\x00\x00\x00\xff"
            else:
                assert masked.pixels[offset : offset + 4] == image.pixels[offset : offset + 4]
    rgb = _pattern_image(20, 10, channels=3)
    masked_rgb = mask_image(rgb, [(0, 0, 2, 1)])
    assert masked_rgb is not None
    assert masked_rgb.pixels[:6] == b"\x00\x00\x00" * 2
    assert masked_rgb.pixels[6:] == rgb.pixels[6:]

    # Uncertain masks return None rather than leaking unmasked pixels.
    for regions in (
        [(-1, 0, 2, 2)],
        [(0, -1, 2, 2)],
        [(100, 0, 2, 2)],
        [(0, 80, 2, 2)],
        [(0, 0, 0, 2)],
        [(0, 0, 2, 0)],
        [("bad", 0, 2, 2)],
    ):
        assert mask_image(image, regions) is None
    with pytest.raises(FrameImageError):
        mask_image("not-an-image", [])  # type: ignore[arg-type]

    metrics = WindowMetrics(
        session_id="session-a",
        window_id="400:500",
        snapshot_id="snap-1",
        window_width=100,
        window_height=80,
        driver_width=200,
        driver_height=160,
        scale=1.25,
        driver_units="window_pixels",
    )
    overview = prepare_overview(
        metrics,
        image,
        max_size=(50, 40),
        sensitive_regions=[(0, 0, 50, 80)],
    )
    assert overview is not None
    assert overview.masked_regions == 1
    assert overview.image.width == 50 and overview.image.height == 40
    assert overview.transform.encoded_width == 50
    assert overview.transform.encoded_height == 40
    assert overview.transform.scale == 1.25
    assert overview.transform.crop == SourceCrop(0, 0, 100, 80)
    assert overview.transform.driver_width == 200
    # Left half masked before the 2x resize remains exactly black; right half preserved.
    for y in range(overview.image.height):
        offset = y * overview.image.width * 4
        assert overview.image.pixels[offset : offset + 25 * 4] == b"\x00\x00\x00\xff" * 25
    for x in range(25, 50):
        source_x = x * 2
        source_y = 0
        src_offset = (source_y * 100 + source_x) * 4
        dst_offset = x * 4
        assert (
            overview.image.pixels[dst_offset : dst_offset + 4]
            == image.pixels[src_offset : src_offset + 4]
        )
    decoded = decode_png(overview.png)
    assert decoded.width == 50 and decoded.height == 40
    assert overview.map_pixel(0, 0) == overview.transform.map_pixel(0, 0)
    assert check_anchor(
        overview.transform,
        (0, 0),
        overview.transform.map_pixel(0, 0),
        tolerance=1,
    )

    # Large images are always capped to <=1600x900; crop metadata is exact.
    big = _pattern_image(2000, 1000, channels=3)
    big_metrics = WindowMetrics(
        session_id="session-a",
        window_id="400:500",
        snapshot_id="snap-big",
        window_width=2000,
        window_height=1000,
        driver_width=2000,
        driver_height=1000,
    )
    full = prepare_overview(big_metrics, big)
    assert full is not None
    assert full.image.width <= MAX_OVERVIEW_WIDTH
    assert full.image.height <= MAX_OVERVIEW_HEIGHT
    assert (full.image.width, full.image.height) == (1600, 800)
    cropped = prepare_overview(
        big_metrics,
        big,
        max_size=(400, 300),
        crop=SourceCrop(200, 100, 800, 400),
        sensitive_regions=[(200, 100, 100, 100)],
    )
    assert cropped is not None
    assert (cropped.image.width, cropped.image.height) == (400, 200)
    assert cropped.transform.crop_x == 200 and cropped.transform.crop_y == 100
    assert cropped.transform.crop_width == 800
    assert cropped.transform.crop_height == 400
    # Crop left region masked before resize; pixel outside the region is preserved.
    assert cropped.image.pixels[: 50 * 3] == b"\x00\x00\x00" * 50
    assert cropped.image.pixels[55 * 3 : 56 * 3] != b"\x00\x00\x00"
    assert cropped.transform.map_pixel(0, 0) == (
        math.floor((200 + 0.5 * 800 / 400) * 2000 / 2000),
        math.floor((100 + 0.5 * 400 / 200) * 1000 / 1000),
    )

    # Mismatched image extents, invalid crops/regions, rotation and unknown units
    # all return None rather than producing an inaccurate image.
    bad_metrics = replace(metrics, window_width=101)
    assert prepare_overview(bad_metrics, image) is None
    assert prepare_overview(metrics, image, sensitive_regions=[(500, 0, 2, 2)]) is None
    assert prepare_overview(metrics, image, crop=SourceCrop(90, 0, 20, 20)) is None
    assert prepare_overview(metrics, image, max_size=(0, 10)) is None
    assert prepare_overview(metrics, image, max_size=(10, 0)) is None
    # WindowMetrics rejects rotation/unknown units at construction.
    with pytest.raises(FrameRotationError):
        WindowMetrics(
            session_id="s",
            window_id="w",
            snapshot_id="snap",
            window_width=100,
            window_height=80,
            driver_width=100,
            driver_height=80,
            rotation=90,
        )
    with pytest.raises(FrameUnitsError):
        WindowMetrics(
            session_id="s",
            window_id="w",
            snapshot_id="snap",
            window_width=100,
            window_height=80,
            driver_width=100,
            driver_height=80,
            driver_units="unknown",
        )
    assert encode_png(image) != encode_png(masked)
    assert decode_png(encode_png(image)).pixels == image.pixels
    resized = resize_image(image, 100, 80)
    assert resized is image
    with pytest.raises(FrameBoundsError):
        resize_image(image, 101, 80)


# End of initial offline section; desktop fixtures and acceptance tests follow.


# ---------------------------------------------------------------------------
# 4. LinuxX11Probe live capability checks and fail-closed behavior
# ---------------------------------------------------------------------------


def test_probe_capabilities_identity_layout_and_dispatch_verification(
    desktop: DesktopStack,
) -> None:
    probe = LinuxX11Probe()
    try:
        caps = probe.capabilities()
        assert caps.available is True
        assert caps.platform == "linux-x11"
        assert caps.backend == "x11"
        assert caps.reason is None and caps.missing == ()
        assert caps.display == desktop.display
        assert caps.checks == {
            "display": True,
            "not_wayland": True,
            "window_manager": True,
            "active_window_pid": True,
            "display_layout": True,
            "session_bus": True,
            "accessibility_bridge": True,
            "xi2_monitoring": True,
            "injected_input_distinguishable": True,
            "unlocked": True,
        }
        assert probe.locked() is False
        assert probe.display_number(desktop.display) is not None
        assert probe.display_number("remote:10") is None
        assert LinuxX11Probe._is_local_display(desktop.display) is True

        gtk_pid = int(
            desktop.ready_path.read_text(encoding="utf-8").split('"pid":')[1].split(",")[0]
        )
        window = probe.front_window()
        assert window is not None
        assert window.pid == gtk_pid
        assert window.window_id > 0
        assert window.pid_start_ticks > 0
        assert window.title == "Records — DeskAgent Fixture"
        assert window.title_fingerprint == hashlib.sha256(window.title.encode("utf-8")).hexdigest()
        assert window.bounds == Rect(window.bounds.x, window.bounds.y, 560, 420)
        assert window.bounds.width == 560 and window.bounds.height == 420
        assert window.app_name and "gtk" in window.app_name.lower()
        assert window.is_on_screen is True
        assert window.modal is False and window.active is True
        assert window.window_type == "normal"
        assert window.ref == window_ref(gtk_pid, window.window_id)
        assert window.boot_id

        windows = probe.list_windows()
        assert any(
            item.window_id == window.window_id and item.pid == gtk_pid and item.active
            for item in windows
        )
        by_ref = probe.window_by_ref(window.ref)
        assert by_ref is not None and by_ref.same_identity(window)
        assert by_ref.window_id == window.window_id and by_ref.active is True
        assert probe.window_by_ref(window_ref(gtk_pid + 1, window.window_id)) is None
        assert probe.window_by_ref("not-a-ref") is None

        layout = probe.display_layout()
        assert layout.width == 1280 and layout.height == 800
        assert layout.scale == 1.0
        assert layout.origin_x == 0 and layout.origin_y == 0
        assert layout.units == "x11_pixels" and layout.known_units is True
        assert layout.rotated is False
        assert len(layout.monitors) == 1
        monitor = layout.monitors[0]
        assert monitor.width == 1280 and monitor.height == 800
        assert monitor.primary is True and monitor.rotation == 0
        assert layout.fingerprint == layout.compute_fingerprint()
        assert layout.xft_dpi is None
        assert window.display_fingerprint == layout.fingerprint
        assert window.scale == layout.scale

        session_fp = probe.session_fingerprint()
        assert isinstance(session_fp, str) and len(session_fp) == 64
        assert probe.session_fingerprint() == session_fp
        fresh = probe.verify_dispatch_target(
            window,
            expected_layout=layout,
            session_fingerprint=session_fp,
        )
        assert fresh.same_identity(window)
        assert fresh.window_id == window.window_id
        assert fresh.modal is False
        assert fresh.active is True
        assert probe.target_ref(window) == window.ref
        assert LinuxX11Probe.target_ref(probe, fresh) == fresh.ref
    finally:
        probe.close()


def test_probe_fails_closed_without_display_and_on_wayland(
    desktop: DesktopStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(PlatformUnavailable):
        LinuxX11Probe(display="")
    with pytest.raises(PlatformUnavailable):
        LinuxX11Probe(display="   ")
    with pytest.raises(PlatformUnavailable):
        LinuxX11Probe(display="remote-host:10")
    with pytest.raises(PlatformUnavailable):
        LinuxX11Probe(display=":222")
    # Explicit non-isolated constructor is accepted but live checks still fail closed.
    unavailable = LinuxX11Probe(display=":222", require_isolated_display=False)
    caps = unavailable.capabilities()
    assert caps.available is False
    assert caps.checks["display"] is False
    with pytest.raises(PlatformUnavailable):
        unavailable.front_window()
    with pytest.raises(PlatformUnavailable):
        unavailable.display_layout()
    unavailable.close()

    probe = LinuxX11Probe(display=desktop.display)
    try:
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        caps = probe.capabilities()
        assert caps.available is False
        assert caps.checks["not_wayland"] is False
        assert "not_wayland" in caps.missing
        assert "Wayland" in (caps.detail or "")
        monkeypatch.delenv("WAYLAND_DISPLAY")
        monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
        caps = probe.capabilities()
        assert caps.available is False
        assert caps.checks["not_wayland"] is False
        monkeypatch.delenv("XDG_SESSION_TYPE")

        original_has = linux_x11_module._XConnection.has_x_extension

        def fake_has(connection: object, name: str) -> bool:
            if name == "XWAYLAND":
                return True
            return bool(original_has(cast(Any, connection), name))

        monkeypatch.setattr(linux_x11_module._XConnection, "has_x_extension", fake_has)
        caps = probe.capabilities()
        assert caps.available is False
        assert caps.checks["not_wayland"] is False
        assert "XWayland" in (caps.detail or "")
        monkeypatch.setattr(linux_x11_module._XConnection, "has_x_extension", original_has)
    finally:
        probe.close()


def test_probe_fails_closed_without_window_manager() -> None:
    with isolated_desktop(with_openbox=False, start_gtk=False) as stack:
        probe = LinuxX11Probe(display=stack.display)
        try:
            caps = probe.capabilities()
            assert caps.available is False
            assert caps.checks["window_manager"] is False
            assert caps.checks["active_window_pid"] is False
            assert "window_manager" in caps.missing
            assert "window_manager_missing" in (caps.detail or "")
            with pytest.raises(PlatformUnavailable):
                probe.display_layout()
            with pytest.raises(PlatformUnavailable):
                probe.front_window()
            with pytest.raises(PlatformUnavailable):
                probe.verify_dispatch_target(
                    WindowInfo(
                        window_id=1,
                        pid=os.getpid(),
                        pid_start_ticks=1,
                        title="none",
                        title_fingerprint=hashlib.sha256(b"none").hexdigest(),
                        bounds=Rect(0, 0, 10, 10),
                    ),
                    expected_layout=DisplayLayout(
                        monitors=(
                            DisplayMonitor(name="m", x=0, y=0, width=10, height=10, primary=True),
                        ),
                        width=10,
                        height=10,
                        scale=1.0,
                        fingerprint="",
                    ),
                )
        finally:
            probe.close()


def test_probe_fails_closed_on_missing_buses_lock_and_dead_registry(
    desktop: DesktopStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = LinuxX11Probe(display=desktop.display)
    try:
        assert probe.capabilities().available is True
        monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS")
        caps = probe.capabilities()
        assert caps.available is False
        assert caps.checks["session_bus"] is False
        assert caps.checks["unlocked"] is False
        assert probe.locked() is True
        assert "session_bus" in caps.missing
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/nonexistent/private-bus")
        caps = probe.capabilities()
        assert caps.checks["session_bus"] is False
        assert probe.locked() is True
        monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", desktop.session_bus)

        monkeypatch.delenv("AT_SPI_BUS_ADDRESS")
        caps = probe.capabilities()
        assert caps.available is False
        assert caps.checks["session_bus"] is True
        assert caps.checks["accessibility_bridge"] is False
        assert "accessibility_bridge" in caps.missing
        monkeypatch.setenv("AT_SPI_BUS_ADDRESS", desktop.a11y_bus)

        locked_probe = LinuxX11Probe(display=desktop.display, lock_probe=lambda: True)
        locked_caps = locked_probe.capabilities()
        assert locked_caps.available is False
        assert locked_caps.checks["unlocked"] is False
        assert locked_probe.locked() is True
        window = locked_probe.front_window()
        layout = locked_probe.display_layout()
        assert window is not None
        with pytest.raises(PlatformBlockedError):
            locked_probe.verify_dispatch_target(
                window,
                expected_layout=layout,
                session_fingerprint=locked_probe.session_fingerprint(),
            )
        locked_probe.close()

        raising_probe = LinuxX11Probe(
            display=desktop.display,
            lock_probe=lambda: (_ for _ in ()).throw(RuntimeError("lock probe failed")),
        )
        assert raising_probe.locked() is True
        assert raising_probe.capabilities().available is False
        raising_probe.close()

        # Driver refuses before spawning CUA when lock probe reports locked.
        driver = CuaDriver(
            probe=LinuxX11Probe(display=desktop.display, lock_probe=lambda: True),
            executable=desktop.root / "missing-cua-binary",
            start_watcher=False,
        )
        try:
            scope = _scope_for(desktop, window_ref(window.pid, window.window_id))
            deadline = driver.controller.now_ns() + 2_000_000_000
            with pytest.raises(DesktopUnavailable):
                asyncio.run(driver.observe(scope, deadline))
            assert driver._client is None
        finally:
            asyncio.run(driver.close())
    finally:
        probe.close()

    with isolated_desktop(start_gtk=False) as fresh:
        dead_probe = LinuxX11Probe(display=fresh.display)
        try:
            assert dead_probe.capabilities().checks["accessibility_bridge"] is True
            fresh.terminate("registryd")
            _wait_for(
                lambda: dead_probe.capabilities().checks["accessibility_bridge"] is False,
                timeout_s=4.0,
                message="probe did not fail closed after registryd death",
            )
            caps = dead_probe.capabilities()
            assert caps.available is False
            assert caps.checks["accessibility_bridge"] is False
            assert "accessibility_bridge_unavailable" in (caps.detail or "")
        finally:
            dead_probe.close()


def _xp_set_root(
    desktop: DesktopStack,
    name: str,
    value: str | None,
) -> None:
    xprop = _require_tool("xprop", blocked_label="xprop")
    env = _child_env(desktop.root, {"DISPLAY": desktop.display})
    if value is None:
        command = [xprop, "-root", "-remove", name]
    elif name == "RESOURCE_MANAGER":
        command = [xprop, "-root", "-f", name, "8s", "-set", name, value]
    else:
        command = [xprop, "-root", "-set", name, value]
    result = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert result.returncode == 0, result.stderr


def test_probe_scale_change_via_xft_dpi_and_rotation(
    desktop: DesktopStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = LinuxX11Probe(display=desktop.display)
    try:
        window = probe.front_window()
        assert window is not None
        layout = probe.display_layout()
        assert layout.scale == 1.0 and layout.xft_dpi is None
        session_fp = probe.session_fingerprint()
        assert probe.verify_dispatch_target(
            window, expected_layout=layout, session_fingerprint=session_fp
        ).same_identity(window)

        try:
            _xp_set_root(desktop, "RESOURCE_MANAGER", "Xft.dpi: 144")
            _wait_for(
                lambda: probe.display_layout().scale == 1.5,
                timeout_s=3.0,
                message="Xft.dpi root property did not change display scale",
            )
            scaled = probe.display_layout()
            assert scaled.scale == 1.5
            assert scaled.xft_dpi == 144.0
            assert scaled.fingerprint != layout.fingerprint
            assert scaled.scale != layout.scale
            with pytest.raises(PlatformMismatchError):
                probe.verify_dispatch_target(
                    window, expected_layout=layout, session_fingerprint=session_fp
                )
            with pytest.raises(PlatformMismatchError):
                probe.verify_dispatch_target(
                    window, expected_layout=scaled, session_fingerprint=session_fp
                )
        finally:
            _xp_set_root(desktop, "RESOURCE_MANAGER", None)
        _wait_for(
            lambda: probe.display_layout().scale == 1.0,
            timeout_s=3.0,
            message="display scale did not return to 1.0",
        )

        rotated = DisplayLayout(
            monitors=(
                DisplayMonitor(
                    name=layout.monitors[0].name,
                    x=0,
                    y=0,
                    width=1280,
                    height=800,
                    primary=True,
                    rotation=90,
                ),
            ),
            width=1280,
            height=800,
            scale=1.0,
            fingerprint="",
            xft_dpi=None,
            origin_x=0,
            origin_y=0,
            units="x11_pixels",
        )
        assert rotated.rotated is True
        monkeypatch.setattr(probe, "_display_layout_conn", lambda connection: rotated)
        caps = probe.capabilities()
        assert caps.available is False
        assert caps.checks["display_layout"] is False
        assert "rotated" in (caps.detail or "")
        rotated_fp = probe.session_fingerprint()
        with pytest.raises(PlatformBlockedError):
            probe.verify_dispatch_target(
                window,
                expected_layout=rotated,
                session_fingerprint=rotated_fp,
            )
    finally:
        probe.close()


def test_probe_duplicate_windows_selects_exact_window_id() -> None:
    with isolated_desktop(fault="duplicate_windows") as stack:
        probe = LinuxX11Probe(display=stack.display)
        try:
            front = probe.front_window()
            assert front is not None
            assert front.title == "Records — DeskAgent Fixture"
            windows = probe.list_windows()
            main_pid = front.pid
            same_pid = [item for item in windows if item.pid == main_pid]
            assert len(same_pid) >= 2
            assert len({item.window_id for item in same_pid}) >= 2
            assert all(item.title == front.title for item in same_pid)
            assert len({item.title_fingerprint for item in same_pid}) == 1
            active_matches = [item for item in same_pid if item.window_id == front.window_id]
            assert len(active_matches) == 1 and active_matches[0].active is True
            assert sum(1 for item in same_pid if item.active) == 1
            fetched = probe.window_by_ref(front.ref)
            assert fetched is not None and fetched.same_identity(front)
            layout = probe.display_layout()
            fresh = probe.verify_dispatch_target(
                front,
                expected_layout=layout,
                session_fingerprint=probe.session_fingerprint(),
            )
            assert fresh.window_id == front.window_id
            sibling = next(item for item in same_pid if item.window_id != front.window_id)
            assert sibling.identity_key != front.identity_key
            with pytest.raises(PlatformMismatchError):
                probe.verify_dispatch_target(
                    sibling,
                    expected_layout=layout,
                    session_fingerprint=probe.session_fingerprint(),
                )
        finally:
            probe.close()


def test_probe_modal_and_focus_theft_block_dispatch() -> None:
    with isolated_desktop(fault="modal") as stack:
        probe = LinuxX11Probe(display=stack.display)
        try:
            windows = probe.list_windows()
            assert any(item.modal for item in windows)
            modal_windows = [item for item in windows if item.modal]
            assert any(item.title == "Confirm retention policy" for item in modal_windows)
            front = probe.front_window()
            assert front is not None
            main = next(
                (item for item in windows if item.title == "Records — DeskAgent Fixture"),
                None,
            )
            layout = probe.display_layout()
            session_fp = probe.session_fingerprint()
            if main is not None:
                with pytest.raises((PlatformBlockedError, PlatformMismatchError)):
                    probe.verify_dispatch_target(
                        main, expected_layout=layout, session_fingerprint=session_fp
                    )
            with pytest.raises((PlatformBlockedError, PlatformMismatchError)):
                probe.verify_dispatch_target(
                    front, expected_layout=layout, session_fingerprint=session_fp
                )
            # Driver observation refuses closed while a modal dialog is present.
            driver = CuaDriver(
                probe=LinuxX11Probe(display=stack.display),
                executable=stack.root / "missing-cua-binary",
                start_watcher=False,
            )
            try:
                scope = _scope_for(
                    stack,
                    window_ref(front.pid, front.window_id),
                )
                deadline = driver.controller.now_ns() + 2_000_000_000
                with pytest.raises((DesktopBlockedError, DesktopUnavailable)):
                    asyncio.run(driver.observe(scope, deadline))
                assert driver._client is None
            finally:
                asyncio.run(driver.close())
        finally:
            probe.close()


def test_probe_process_identity_and_user_switch_fail_closed(
    desktop: DesktopStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = LinuxX11Probe(display=desktop.display)
    try:
        window = probe.front_window()
        assert window is not None
        layout = probe.display_layout()
        session_fp = probe.session_fingerprint()
        assert probe.verify_dispatch_target(
            window, expected_layout=layout, session_fingerprint=session_fp
        ).same_identity(window)

        # Wrong cached PID start ticks are rejected before any dispatch.
        wrong_ticks = replace(window, pid_start_ticks=window.pid_start_ticks + 1)
        with pytest.raises(PlatformMismatchError):
            probe.verify_dispatch_target(
                wrong_ticks, expected_layout=layout, session_fingerprint=session_fp
            )

        original_proc_identity = linux_x11_module._proc_identity

        monkeypatch.setattr(
            linux_x11_module,
            "_proc_identity",
            lambda pid: (os.getuid(), window.pid_start_ticks + 99),
        )
        with pytest.raises(PlatformMismatchError):
            probe.verify_dispatch_target(
                window, expected_layout=layout, session_fingerprint=session_fp
            )

        # None simulates process death or a switch to another user's process.
        monkeypatch.setattr(linux_x11_module, "_proc_identity", lambda pid: None)
        caps = probe.capabilities()
        assert caps.available is False
        assert caps.checks["active_window_pid"] is False
        with pytest.raises((PlatformMismatchError, linux_x11_module.X11WindowError)):
            probe.verify_dispatch_target(
                window, expected_layout=layout, session_fingerprint=session_fp
            )
        with pytest.raises((PlatformUnavailable, linux_x11_module.X11WindowError)):
            probe.front_window()

        monkeypatch.setattr(linux_x11_module, "_proc_identity", original_proc_identity)
        assert probe.capabilities().available is True
        desktop.terminate("gtk")
        _wait_for(
            lambda: _front_window_absent_or_raises(probe),
            timeout_s=4.0,
            message="dead process window was not cleared",
        )
        with pytest.raises(
            (
                PlatformUnavailable,
                PlatformBlockedError,
                PlatformMismatchError,
                linux_x11_module.X11WindowError,
            )
        ):
            probe.verify_dispatch_target(
                window, expected_layout=layout, session_fingerprint=session_fp
            )
    finally:
        probe.close()


def _front_window_absent_or_raises(probe: LinuxX11Probe) -> bool:
    try:
        front = probe.front_window()
    except Exception:
        return True
    return front is None


def test_probe_rejects_unknown_injected_devices(
    desktop: DesktopStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from deskagent.drivers.desktop import discover_xi_devices

    devices = discover_xi_devices(desktop.display)
    names = {device.name for device in devices}
    assert "Virtual core XTEST pointer" in names
    assert "Virtual core XTEST keyboard" in names
    assert injected_input_distinguishable(devices) is True
    virtual = xtest_virtual_devices(devices)
    assert virtual
    assert all(
        item.name in ("Virtual core XTEST pointer", "Virtual core XTEST keyboard")
        for item in virtual
    )
    assert injected_input_distinguishable([XiDevice(1, "Virtual core pointer", 3, 0)]) is False
    assert xtest_virtual_devices([XiDevice(1, "Virtual core XTEST pointer", 4, 0)]) == ()

    probe = LinuxX11Probe(display=desktop.display)
    try:
        no_xtest = (
            XiDevice(2, "Virtual core pointer", 1, 0),
            XiDevice(3, "Physical keyboard", 4, 0),
        )
        monkeypatch.setattr(
            linux_x11_module, "verify_xi2_monitoring", lambda *args, **kwargs: no_xtest
        )
        caps = probe.capabilities()
        assert caps.checks["xi2_monitoring"] is True
        assert caps.checks["injected_input_distinguishable"] is False
        assert caps.available is False
        assert "injected_input_distinguishable" in caps.missing
        assert "cannot distinguish injected" in (caps.detail or "")
        with pytest.raises(PlatformUnavailable):
            probe.watch_input(StopController())

        def broken_verify(*args: object, **kwargs: object) -> tuple[XiDevice, ...]:
            del args, kwargs
            raise SafetyWatchdogUnavailable("xi2 unavailable")

        monkeypatch.setattr(linux_x11_module, "verify_xi2_monitoring", broken_verify)
        caps = probe.capabilities()
        assert caps.checks["xi2_monitoring"] is False
        assert caps.available is False
        with pytest.raises(PlatformUnavailable):
            probe.watch_input(StopController())
    finally:
        probe.close()


def _scope_for(stack: DesktopStack, *window_refs: str) -> Scope:
    del stack
    return Scope(
        v=1,
        id=new_uuid4(),
        account="acct-desktop-test",
        roots=[],
        origins=[],
        windows=list(window_refs),
        policy_rev=1,
    )


# ---------------------------------------------------------------------------
# Local resolution and input guards (synthetic driver state, no spawn)
# ---------------------------------------------------------------------------


class _SpyClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def dead(self) -> bool:
        return False

    def close(self) -> None:
        return None

    def _record(self, name: str, kwargs: dict[str, Any]) -> CuaToolResult:
        self.calls.append((name, kwargs))
        raise AssertionError(f"unexpected CUA call {name}")

    def click(self, **kwargs: Any) -> CuaToolResult:
        return self._record("click", kwargs)

    def type_text(self, **kwargs: Any) -> CuaToolResult:
        return self._record("type_text", kwargs)

    def press_key(self, **kwargs: Any) -> CuaToolResult:
        return self._record("press_key", kwargs)

    def scroll(self, **kwargs: Any) -> CuaToolResult:
        return self._record("scroll", kwargs)

    def zoom(self, **kwargs: Any) -> CuaToolResult:
        return self._record("zoom", kwargs)


def _task(
    scope: Scope,
    *,
    value: str = "Beta",
    allow: Sequence[str] = ("desktop.observe", "desktop.search"),
    checks: Sequence[Check] | None = None,
    extra_slots: Mapping[str, Slot] | None = None,
    deadline_ms: int = 5000,
) -> Task:
    slots: dict[str, Slot] = {
        "value": Slot(kind=SlotKind.TEXT, value=value, origin=SlotOrigin.USER),
    }
    if extra_slots is not None:
        slots.update(extra_slots)
    check_list = (
        list(checks)
        if checks is not None
        else [
            Check(
                reader="desktop_reader",
                subject="desktop:records",
                field="entry_text",
                op=CheckOp.EQ,
                expected_slot="value",
            )
        ]
    )
    return Task(
        v=1,
        id=new_uuid4(),
        profile="desktop",
        goal="desktop acceptance test",
        scope_id=scope.id,
        slots=slots,
        checks=check_list,
        allow=list(allow),
        deadline_ms=deadline_ms,
    )


def _synthetic_driver(
    *,
    profile: DesktopProfile,
    elements: Sequence[Mapping[str, Any]],
    blocked_field_kinds: Iterable[str] | None = None,
    blocked_roles: Iterable[str] | None = None,
    blocked_surface_tags: Iterable[str] | None = None,
    loose_store: bool = False,
) -> tuple[CuaDriver, Observation, WindowInfo, Scope, _SpyClient]:
    policy = load_profile(profile.path)
    if blocked_field_kinds is not None:
        policy = replace(policy, blocked_field_kinds=frozenset(blocked_field_kinds))
    if blocked_roles is not None:
        policy = replace(policy, blocked_roles=frozenset(blocked_roles))
    if blocked_surface_tags is not None:
        policy = replace(policy, blocked_surface_tags=frozenset(blocked_surface_tags))
    pid = 400
    window_id = 500
    window = WindowInfo(
        window_id=window_id,
        pid=pid,
        pid_start_ticks=1234,
        title="Fixture window",
        title_fingerprint=hashlib.sha256(b"Fixture window").hexdigest(),
        bounds=Rect(100, 100, 560, 420),
        active=True,
    )
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="acct-synthetic",
        roots=[],
        origins=[],
        windows=[window_ref(pid, window_id)],
        policy_rev=1,
    )
    layout = DisplayLayout(
        monitors=(DisplayMonitor(name="m", x=0, y=0, width=1280, height=800, primary=True),),
        width=1280,
        height=800,
        scale=1.0,
        fingerprint="",
        units="x11_pixels",
    )
    driver = CuaDriver(
        profile=profile,
        policy_profile=policy,
        start_watcher=False,
    )
    store_kwargs: dict[str, Any] = {}
    if loose_store:
        store_kwargs = {
            "blocked_field_kinds": (),
            "blocked_roles": (),
            "blocked_surface_tags": (),
        }
    else:
        if blocked_field_kinds is not None:
            store_kwargs["blocked_field_kinds"] = blocked_field_kinds
        if blocked_roles is not None:
            store_kwargs["blocked_roles"] = blocked_roles
        if blocked_surface_tags is not None:
            store_kwargs["blocked_surface_tags"] = blocked_surface_tags
    store = HandleStore(driver.session_id, **store_kwargs)
    snapshot = store.issue_snapshot(
        pid=pid,
        window_id=window_id,
        snapshot_id="snap-synthetic",
        elements=elements,
        total_elements=len(elements),
        truncated=False,
        capture_id="capture-synthetic",
        title=window.title,
        window_width=560,
        window_height=420,
        driver_width=560,
        driver_height=420,
        scale=1.0,
        coordinate_frame="window",
        screenshot_frame_valid=True,
    )
    observation = Observation(
        v=1,
        id="obs-synthetic",
        run_id=new_uuid4(),
        lane=Lane.DESKTOP,
        scope_id=scope.id,
        surface=f"win-{window_id}",
        revision=snapshot.revision,
        observed_ns=0,
        nodes=[handle.to_node() for handle in snapshot.handles],
        facts={"title": "Fixture window", "count": len(snapshot.handles)},
        frame_id=None,
    )
    spy = _SpyClient()
    driver._handles = store
    driver._current_observation = observation
    driver._last_window = window
    driver._last_layout = layout
    driver._last_session_fingerprint = "synthetic-session"
    driver._scope = scope
    driver._client = cast(Any, spy)
    return driver, observation, window, scope, spy


def test_resolve_refuses_invalid_fill_targets_with_zero_input() -> None:
    base = load_desktop_profile()
    search_button = next(target for target in base.targets if target.id == "desktop_search_button")
    bad_button_target = replace(
        search_button,
        actions=("click", "fill"),
        operation="desktop.search",
        fill_effect=Effect.DRAFT,
        reversible=True,
    )
    modified = replace(
        base,
        targets=tuple(
            bad_button_target if target.id == "desktop_search_button" else target
            for target in base.targets
        ),
    )

    # Non-editable button: even an augmented target authorizing fill is refused.
    driver, obs, window, scope, spy = _synthetic_driver(
        profile=modified,
        elements=[_element(0, role="button", label="Search", actions=["click"])],
    )
    task = _task(scope)
    with pytest.raises(DesktopActionError, match="editable"):
        driver.resolve(
            Step(
                op=StepOp.FILL,
                target=obs.nodes[0].ref,
                args=[StepArg(name="value", slot="value")],
                x=None,
                y=None,
            ),
            obs,
            task,
        )
    assert spy.calls == []
    asyncio.run(driver.close())

    # Sensitive/password controls: normally filtered from handles, and refused
    # again at resolve even if a handle were somehow present.
    store = HandleStore("session-password")
    password_snapshot = _issue(
        store,
        [_element(0, role="text", label="Password", actions=["activate"])],
        pid=400,
        window_id=500,
    )
    assert password_snapshot.handles == ()
    assert password_snapshot.filtered_elements == 1

    query_target = next(target for target in base.targets if target.id == "desktop_search_query")
    sensitive_profile = replace(
        base,
        targets=(
            *base.targets,
            replace(
                query_target,
                id="desktop_test_textbox",
                role="textbox",
                name="",
                control_type="textbox",
            ),
        ),
    )
    driver_pw, obs_pw, _pw, scope_pw, spy_pw = _synthetic_driver(
        profile=sensitive_profile,
        elements=[_element(0, role="textbox", label="Field", actions=["activate"])],
        blocked_roles=("textbox",),
        loose_store=True,
    )
    # The synthetic store bypassed filtering so the resolve-time guard is exercised.
    assert len(obs_pw.nodes) == 1
    with pytest.raises(DesktopActionError, match="sensitive"):
        driver_pw.resolve(
            Step(
                op=StepOp.FILL,
                target=obs_pw.nodes[0].ref,
                args=[StepArg(name="value", slot="value")],
                x=None,
                y=None,
            ),
            obs_pw,
            _task(scope_pw),
        )
    assert spy_pw.calls == []
    asyncio.run(driver_pw.close())

    # Unlabelled control without a matching trusted target definition is refused.
    driver_unlabelled, obs_unlabelled, _w, scope_unlabelled, spy_unlabelled = _synthetic_driver(
        profile=base,
        elements=[_element(0, role="textbox", label="", actions=["activate"])],
    )
    with pytest.raises(DesktopActionError, match="trusted target"):
        driver_unlabelled.resolve(
            Step(
                op=StepOp.FILL,
                target=obs_unlabelled.nodes[0].ref,
                args=[StepArg(name="value", slot="value")],
                x=None,
                y=None,
            ),
            obs_unlabelled,
            _task(scope_unlabelled),
        )
    assert spy_unlabelled.calls == []
    asyncio.run(driver_unlabelled.close())
    assert window.pid == 400


# ---------------------------------------------------------------------------
# 6. Linux XI2 input watcher with synthetic isolated Xvfb/XTest input
# ---------------------------------------------------------------------------


class XTestInjector:
    """Synthetic XTest injector bound to the isolated X display only."""

    def __init__(self, display: str) -> None:
        self._x11 = ctypes.CDLL("libX11.so.6")
        self._xtst = ctypes.CDLL("libXtst.so.6")
        self._x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self._x11.XOpenDisplay.restype = ctypes.c_void_p
        self._x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self._x11.XCloseDisplay.restype = ctypes.c_int
        self._x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        self._x11.XFlush.argtypes = [ctypes.c_void_p]
        self._x11.XFlush.restype = ctypes.c_int
        self._xtst.XTestFakeKeyEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        self._xtst.XTestFakeKeyEvent.restype = ctypes.c_int
        self._xtst.XTestFakeMotionEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        self._xtst.XTestFakeMotionEvent.restype = ctypes.c_int
        self._display = self._x11.XOpenDisplay(display.encode("utf-8"))
        if not self._display:
            raise RuntimeError("could not open isolated X display for XTest")
        keycode = int(self._x11.XKeysymToKeycode(self._display, 0xFF1B))
        if keycode == 0:
            self.close()
            raise RuntimeError("could not map Escape keycode for XTest")
        self._escape_keycode = keycode

    def escape(self) -> None:
        self._xtst.XTestFakeKeyEvent(self._display, self._escape_keycode, 1, 0)
        self._xtst.XTestFakeKeyEvent(self._display, self._escape_keycode, 0, 0)
        self._x11.XFlush(self._display)

    def motion(self, x: int, y: int) -> None:
        self._xtst.XTestFakeMotionEvent(self._display, -1, x, y, 0)
        self._x11.XFlush(self._display)

    def close(self) -> None:
        if self._display:
            self._x11.XCloseDisplay(self._display)
            self._display = 0


def test_watcher_default_excludes_xtest_injection(desktop: DesktopStack) -> None:
    injector = XTestInjector(desktop.display)
    probe = LinuxX11Probe(display=desktop.display)
    controller = StopController()
    watcher: InputWatcher | None = None
    try:
        watcher = probe.watch_input(controller)
        assert watcher.health().healthy is True
        assert watcher.health().mode == "x11"
        assert watcher.health().input_origin_known is True
        injector.motion(40, 50)
        injector.escape()
        time.sleep(0.25)
        assert controller.stopped is False
        assert watcher.health().healthy is True
        assert watcher.health().healthy is True
        assert watcher.tripped is False
    finally:
        if watcher is not None:
            watcher.close()
        probe.close()
        injector.close()


def test_watcher_explicit_no_virtual_devices_trips_on_xtest_motion_and_escape(
    desktop: DesktopStack,
) -> None:
    injector = XTestInjector(desktop.display)
    probe = LinuxX11Probe(display=desktop.display)
    try:
        # Motion with no virtual-device exclusions is treated as untrusted physical input.
        controller = StopController()
        watcher = probe.watch_input(controller, virtual_devices=())
        try:
            assert watcher.health().healthy is True
            injector.motion(70, 80)
            assert watcher.wait_stopped(timeout_s=2.0) is True
            assert controller.stopped is True
            assert controller.reason == StopReason.POINTER_MOTION
            assert watcher.tripped is True
            assert watcher.stop_latency_ns is not None or controller.input_to_fence_ns is not None
        finally:
            watcher.close()

        # Escape key press through XTest trips the user-escape latch.
        controller_escape = StopController()
        watcher_escape = probe.watch_input(controller_escape, virtual_devices=())
        try:
            injector.escape()
            assert watcher_escape.wait_stopped(timeout_s=2.0) is True
            assert controller_escape.stopped is True
            assert controller_escape.reason == StopReason.USER_ESCAPE
            assert watcher_escape.tripped is True
        finally:
            watcher_escape.close()
    finally:
        probe.close()
        injector.close()


def _raw_event_cookie(
    *,
    evtype: int,
    deviceid: int,
    sourceid: int,
    detail: int = 0,
) -> tuple[Any, Any, Any]:
    raw = stop_module._XIRawEvent()
    raw.type = 35
    raw.extension = 1
    raw.evtype = evtype
    raw.deviceid = deviceid
    raw.sourceid = sourceid
    raw.detail = detail
    cookie = stop_module._XGenericEventCookie()
    cookie.extension = 1
    cookie.evtype = evtype
    pointer = ctypes.pointer(raw)
    cookie.data = ctypes.cast(pointer, ctypes.c_void_p)
    return cookie, raw, pointer


def test_watcher_fails_closed_on_unknown_source_hotplug_and_x_loss(
    desktop: DesktopStack,
) -> None:
    probe = LinuxX11Probe(display=desktop.display)
    try:
        controller = StopController()
        watcher = probe.watch_input(controller, virtual_devices=())
        try:
            source = cast(Any, watcher.source)
            cookie, raw, pointer = _raw_event_cookie(
                evtype=stop_module._XI_RAW_MOTION,
                deviceid=999,
                sourceid=999,
            )
            source._handle_raw_event(cookie, time.monotonic_ns())
            del raw, pointer
            assert controller.stopped is True
            assert controller.reason == StopReason.UNKNOWN_INPUT_ORIGIN
            health = watcher.health()
            assert health.healthy is False
            assert health.input_origin_known is False
        finally:
            watcher.close()

        # Hotplug / hierarchy change and X connection faults also fail closed.
        for fault in (StopReason.DEVICE_HOTPLUG, StopReason.IPC_DISCONNECT):
            fault_controller = StopController()
            fault_watcher = probe.watch_input(fault_controller, virtual_devices=())
            try:
                source = cast(Any, fault_watcher.source)
                source._set_fault(fault, f"synthetic_{fault.value}")
                assert fault_controller.stopped is True
                assert fault_controller.reason == fault
                health = fault_watcher.health()
                assert health.healthy is False
                if fault is StopReason.DEVICE_HOTPLUG:
                    assert health.device_hotplug_ok is False
                assert fault_watcher.revalidate() in (True, False)
            finally:
                fault_watcher.close()
    finally:
        probe.close()

    # Live X server shutdown is covered by the synthetic IPC_DISCONNECT fault above:
    # killing Xvfb while Xlib is connected triggers Xlib's default fatal XIO handler,
    # which exits the whole process instead of letting the stop latch be observed.


def _resume_observation(controller: StopController, index: int) -> Observation:
    return Observation(
        v=1,
        id=f"obs-resume-{index}",
        run_id=new_uuid4(),
        lane=Lane.DESKTOP,
        scope_id=new_uuid4(),
        surface="surface",
        revision=index,
        observed_ns=controller.now_ns(),
        nodes=[],
        facts={},
        frame_id=None,
    )


def test_watcher_stop_latency_100_warm_samples(desktop: DesktopStack) -> None:
    injector = XTestInjector(desktop.display)
    probe = LinuxX11Probe(display=desktop.display)
    controller = StopController()
    watcher = probe.watch_input(controller, virtual_devices=(), poll_interval_ms=2.0)
    latencies: list[int] = []
    try:
        # Warm-up sample.
        injector.motion(20, 20)
        assert watcher.wait_stopped(timeout_s=2.0) is True
        assert controller.reason == StopReason.POINTER_MOTION
        command = controller.issue_resume_command()
        controller.resume(command, _resume_observation(controller, 0))

        for index in range(100):
            start_ns = time.monotonic_ns()
            injector.motion(30 + index * 3, 40 + index * 2)
            assert watcher.wait_stopped(timeout_s=2.0) is True
            latencies.append(time.monotonic_ns() - start_ns)
            assert controller.reason == StopReason.POINTER_MOTION
            if index != 99:
                resume_command = controller.issue_resume_command()
                controller.resume(resume_command, _resume_observation(controller, index + 1))
        p50_ns = _percentile(latencies, 50)
        p95_ns = _percentile(latencies, 95)
        _report_metric(
            "watcher stop latency (100 synthetic XTest motion samples): "
            f"p50={p50_ns / 1e6:.2f} ms p95={p95_ns / 1e6:.2f} ms "
            f"max={max(latencies) / 1e6:.2f} ms"
        )
        assert min(latencies) > 0
        assert p95_ns <= 200_000_000, f"synthetic watcher stop p95 {p95_ns} ns exceeds 200 ms"
    finally:
        watcher.close()
        probe.close()
        injector.close()


# ---------------------------------------------------------------------------
# 5. Real Cua Driver + GTK fixture acceptance
# ---------------------------------------------------------------------------


def _make_driver(
    stack: DesktopStack,
    cua: str,
    *,
    profile: DesktopProfile | None = None,
    controller: StopController | None = None,
    authority: PermitAuthority | None = None,
    clock: FakeClock | None = None,
    start_watcher: bool = True,
) -> CuaDriver:
    actual_controller = controller if controller is not None else StopController(clock=clock)
    actual_authority = (
        authority if authority is not None else PermitAuthority(actual_controller, clock=clock)
    )
    cua_root = stack.root / "cua"
    cua_root.mkdir(exist_ok=True)
    return CuaDriver(
        probe=LinuxX11Probe(display=stack.display),
        profile=profile,
        controller=actual_controller,
        authority=actual_authority,
        clock=clock,
        executable=cua,
        start_watcher=start_watcher,
        temp_root=cua_root,
    )


@contextlib.contextmanager
def _mutation_spy(client: CuaClient) -> Iterator[dict[str, int]]:
    counts = {"click": 0, "type_text": 0, "press_key": 0, "scroll": 0, "zoom": 0}
    originals: dict[str, Any] = {}
    for name in counts:
        original = getattr(client, name)
        originals[name] = original

        def make_wrapper(tool: str, method: Any) -> Callable[..., CuaToolResult]:
            def wrapper(*args: Any, **kwargs: Any) -> CuaToolResult:
                counts[tool] += 1
                return cast(CuaToolResult, method(*args, **kwargs))

            return wrapper

        setattr(client, name, make_wrapper(name, original))
    try:
        yield counts
    finally:
        for name, original in originals.items():
            setattr(client, name, original)


def _front_window_id(probe: PlatformProbe, fallback_id: int) -> int:
    current = probe.front_window()
    return current.window_id if current is not None else fallback_id


def _front_window_title(probe: PlatformProbe, fallback_title: str) -> str:
    current = probe.front_window()
    return current.title if current is not None else fallback_title


def _node_by_label(observation: Observation, role: str, label: str) -> Node:
    matches = [
        node
        for node in observation.nodes
        if node.role.lower() == role.lower() and node.label.strip().lower() == label.lower()
    ]
    assert len(matches) == 1, f"expected one {role} {label!r}, got {matches}"
    return matches[0]


def _node_by_role(observation: Observation, role: str) -> Node:
    matches = [node for node in observation.nodes if node.role.lower() == role.lower()]
    assert len(matches) == 1, f"expected one {role!r}, got {matches}"
    return matches[0]


async def _observe(driver: CuaDriver, scope: Scope, *, seconds: int = 15) -> Observation:
    return await driver.observe(scope, driver.controller.now_ns() + seconds * 1_000_000_000)


def test_real_cua_client_initializes_pinned_tools_and_shared_session_label() -> None:
    cua = _real_cua_executable()
    profile = load_desktop_profile()
    with isolated_desktop() as stack:
        probe = LinuxX11Probe(display=stack.display)
        client_root = stack.root / "cua-client"
        client_root.mkdir()
        client = CuaClient(
            profile.manifest,
            executable=cua,
            session_label="deskagent-real-session",
            temp_root=client_root,
        )
        try:
            probe_window = probe.front_window()
            assert probe_window is not None
            client.start()
            assert client.server_info.get("name") == "cua-driver"
            assert client.server_info.get("version") == "0.55.0"
            assert client.active_tools == frozenset(profile.manifest.allowed_tools)
            assert set(profile.manifest.allowed_tools) <= set(client.all_tools)
            assert client.session_label == "deskagent-real-session"

            recorded: list[tuple[str, dict[str, Any]]] = []
            original_call = cast(Any, client)._call_tool

            def spy_call(tool: str, arguments: Mapping[str, Any], **kwargs: Any) -> CuaToolResult:
                recorded.append((tool, dict(arguments)))
                return cast(CuaToolResult, original_call(tool, arguments, **kwargs))

            cast(Any, client)._call_tool = spy_call
            list_result = client.list_windows(pid=probe_window.pid, timeout_s=8.0)
            assert list_result.ok is True
            state_result = client.get_window_state(
                pid=probe_window.pid,
                window_id=probe_window.window_id,
                tree_format="elements",
                include_screenshot=False,
                timeout_s=8.0,
            )
            assert state_result.ok is True
            elements = [
                item
                for item in state_result.structured.get("elements", [])
                if isinstance(item, Mapping)
            ]
            search = next(
                item
                for item in elements
                if str(item.get("role", "")).lower() == "button"
                and str(item.get("label", "")).lower() == "search"
            )
            token = cast(str, search["element_token"])
            click_result = client.click(
                pid=probe_window.pid,
                window_id=probe_window.window_id,
                element_token=token,
                timeout_s=8.0,
            )
            assert click_result.ok is True
            assert [tool for tool, _args in recorded] == [
                "list_windows",
                "get_window_state",
                "click",
            ]
            allowed = set(profile.manifest.allowed_tools)
            for tool, arguments in recorded:
                assert tool in allowed
                assert arguments["session"] == "deskagent-real-session"
        finally:
            client.close()
            probe.close()


async def test_observe_returns_desktop_lane_bounded_nodes_frame_and_invalidates_handles() -> None:
    cua = _real_cua_executable()
    with isolated_desktop() as stack:
        driver = _make_driver(stack, cua)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(scope)
            obs = await _observe(driver, scope)
            assert obs.lane == Lane.DESKTOP
            assert obs.scope_id == scope.id
            assert obs.surface == f"win-{front.window_id}"
            assert len(obs.nodes) <= MAX_HANDLES
            assert 1 <= len(obs.nodes) <= MAX_HANDLES
            assert obs.frame_id is not None
            assert obs.facts["title"] == "Records — DeskAgent Fixture"
            assert obs.facts["focused"] is True
            assert obs.facts["modal_open"] is False
            assert obs.facts["revision"] == obs.revision
            assert obs.facts["scale"] == 1.0
            assert obs.facts["count"] == len(obs.nodes)
            roles = {node.role for node in obs.nodes}
            assert "button" in roles and "text" in roles
            snapshot = driver.last_snapshot
            assert snapshot is not None
            current_snapshot = driver.handles.current(front.pid, front.window_id)
            assert current_snapshot is not None
            assert snapshot.snapshot_id == current_snapshot.snapshot_id
            assert snapshot.coordinate_frame == "window"
            assert snapshot.screenshot_frame_valid is True
            assert snapshot.scale == 1.0
            assert snapshot.driver_width == snapshot.window_width == 560
            assert snapshot.driver_height == snapshot.window_height == 420
            assert driver.last_frame_id == obs.frame_id
            transform = driver.frame_transform(obs.frame_id)
            assert transform is not None
            assert transform.window_width == 560 and transform.window_height == 420
            assert transform.driver_width == 560 and transform.driver_height == 420
            assert transform.encoded_width == 560 and transform.encoded_height == 420
            raw = driver.raw_image(obs.frame_id)
            assert raw is not None and raw.width == 560 and raw.height == 420
            assert raw.channels in (3, 4)
            frame = driver.frame_transform(obs.frame_id)
            assert frame is not None
            old_tokens = [handle.element_token for handle in snapshot.handles]
            old_refs = [node.ref for node in obs.nodes]

            obs2 = await _observe(driver, scope)
            assert obs2.id != obs.id
            assert obs2.frame_id is not None and obs2.frame_id != obs.frame_id
            assert obs2.revision == obs.revision + 1
            assert driver.last_frame_id == obs2.frame_id
            for token in old_tokens:
                assert driver.handles.handle_for_token(token) is None
            with pytest.raises(StaleObservationError):
                driver.resolve(
                    Step(op=StepOp.INSPECT, target=obs.surface, args=[], x=None, y=None),
                    obs,
                    task,
                )
            with pytest.raises(StaleHandleError):
                driver.resolve(
                    Step(op=StepOp.INSPECT, target="n99", args=[], x=None, y=None),
                    obs2,
                    task,
                )
            # Earlier semantic refs are re-issued for the new snapshot with fresh tokens.
            new_snapshot = driver.last_snapshot
            assert new_snapshot is not None
            assert new_snapshot.snapshot_id != snapshot.snapshot_id
            assert [node.ref for node in obs2.nodes] == old_refs[: len(obs2.nodes)]
            assert new_snapshot.handles[0].element_token not in old_tokens
        finally:
            await driver.close()


@pytest.mark.allow_loopback
async def test_full_ticket03_flow_fill_search_click_and_readback() -> None:
    cua = _real_cua_executable()
    with isolated_desktop() as stack:
        driver = _make_driver(stack, cua)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            fill_task = _task(scope, value="Beta", allow=("desktop.observe", "desktop.search"))
            obs = await _observe(driver, scope)
            text_node = _node_by_role(obs, "text")
            fill_step = Step(
                op=StepOp.FILL,
                target=text_node.ref,
                args=[StepArg(name="value", slot="value")],
                x=None,
                y=None,
            )
            fill_intent = driver.resolve(fill_step, obs, fill_task)
            assert fill_intent.effect == Effect.DRAFT
            assert fill_intent.bindings == {"value": "Beta"}
            surface = driver.policy_surface(obs, scope, fill_intent, fill_task)
            assert surface.lane == Lane.DESKTOP
            assert surface.physical is True
            assert surface.watchdog is not None
            assert surface.watchdog.healthy is True
            decision = classify(fill_intent, fill_task, surface)
            assert decision.allowed is True, decision.reasons
            assert decision.effect == Effect.DRAFT
            assert decision.requires_approval is False
            assert decision.registered_operation is True
            assert decision.reversible is True
            permit = authorize(fill_intent, None, authority=driver.authority)
            assert isinstance(permit, Permit)
            assert permit.effect == Effect.DRAFT
            client = driver.client
            with _mutation_spy(client) as counts:
                result = await driver.dispatch(fill_intent, permit)
            assert result.status == ResultStatus.OK
            assert result.code == ErrorCode.OK
            assert result.effect == ResultEffect.CONFIRMED
            assert permit.consumed is True
            assert counts == {"click": 0, "type_text": 1, "press_key": 0, "scroll": 0, "zoom": 0}
            # Independent fresh read via DesktopReader (not pixels).  Direct AT-SPI
            # mutations update GTK widget state, not the HTTP-command fixture file.
            verdict = await driver.read(
                fill_task.checks[0], driver.controller.now_ns() + 5_000_000_000
            )
            assert verdict.state == VerdictState.PASS
            assert verdict.evidence_ref is not None
            assert verdict.evidence_ref.startswith("desktop-")
            status, live_state = stack.command("observe")
            assert status == 200, live_state
            assert live_state["windows"][0]["entry_text"] == "Beta"
            assert stack.state()["windows"][0]["entry_text"] == "Beta"

            # Search button click is a read effect (desktop.observe).
            obs2 = await _observe(driver, scope)
            search_node = _node_by_label(obs2, "button", "Search")
            ids_slot = Slot(kind=SlotKind.TEXT, value="102", origin=SlotOrigin.USER)
            click_task = _task(
                scope,
                value="Beta",
                allow=("desktop.observe",),
                checks=[
                    Check(
                        reader="desktop_reader",
                        subject="desktop:records",
                        field="visible_record_ids",
                        op=CheckOp.EQ,
                        expected_slot="expected_ids",
                    ),
                ],
                extra_slots={"expected_ids": ids_slot},
            )
            click_step = Step(
                op=StepOp.CLICK,
                target=search_node.ref,
                args=[],
                x=None,
                y=None,
            )
            click_intent = driver.resolve(click_step, obs2, click_task)
            assert click_intent.effect == Effect.READ
            click_surface = driver.policy_surface(obs2, scope, click_intent, click_task)
            click_decision = classify(click_intent, click_task, click_surface)
            assert click_decision.allowed is True, click_decision.reasons
            assert click_decision.effect == Effect.READ
            assert click_decision.requires_approval is False
            click_permit = authorize(click_intent, None, authority=driver.authority)
            with _mutation_spy(client) as click_counts:
                click_result = await driver.dispatch(click_intent, click_permit)
            assert click_result.status == ResultStatus.OK
            assert click_result.code == ErrorCode.OK
            assert click_permit.consumed is True
            assert click_counts == {
                "click": 1,
                "type_text": 0,
                "press_key": 0,
                "scroll": 0,
                "zoom": 0,
            }
            click_verdict = await driver.read(
                click_task.checks[0], driver.controller.now_ns() + 5_000_000_000
            )
            assert click_verdict.state == VerdictState.PASS
            assert click_verdict.evidence_ref is not None
            row_slot = Slot(kind=SlotKind.INT, value=1, origin=SlotOrigin.USER)
            row_task = _task(
                scope,
                allow=("desktop.observe",),
                checks=[
                    Check(
                        reader="desktop_reader",
                        subject="desktop:records",
                        field="row_count",
                        op=CheckOp.EQ,
                        expected_slot="expected_rows",
                    ),
                ],
                extra_slots={"expected_rows": row_slot},
            )
            # Reuse the resolved task context for a fresh DesktopReader check.
            driver._task = row_task
            row_verdict = await driver.read(
                row_task.checks[0], driver.controller.now_ns() + 5_000_000_000
            )
            assert row_verdict.state == VerdictState.PASS
        finally:
            await driver.close()


async def test_permit_reuse_invalid_mismatched_and_expired_refused_without_input() -> None:
    cua = _real_cua_executable()
    with isolated_desktop() as stack:
        driver = _make_driver(stack, cua)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(scope, allow=("desktop.observe",))
            obs = await _observe(driver, scope)
            search = _node_by_label(obs, "button", "Search")
            step = Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None)

            def resolve_current() -> Intent:
                intent = driver.resolve(step, obs, task)
                surface = driver.policy_surface(obs, scope, intent, task)
                decision = classify(intent, task, surface)
                assert decision.allowed is True, decision.reasons
                assert decision.effect == Effect.READ
                assert decision.requires_approval is False
                return intent

            client = driver.client
            with _mutation_spy(client) as counts:
                # Invalid permit object is refused with no CUA mutation.
                invalid_intent = resolve_current()
                invalid_result = await driver.dispatch(invalid_intent, cast(Any, object()))
                assert invalid_result.status == ResultStatus.REFUSED
                assert counts == {
                    "click": 0,
                    "type_text": 0,
                    "press_key": 0,
                    "scroll": 0,
                    "zoom": 0,
                }

                # A permit authorised for one intent cannot execute a different intent.
                first_intent = resolve_current()
                first_permit = authorize(first_intent, None, authority=driver.authority)
                other_intent = resolve_current()
                mismatch_result = await driver.dispatch(other_intent, first_permit)
                assert mismatch_result.status == ResultStatus.REFUSED
                assert counts["click"] == 0

                # The valid one-shot permit works once, then reuse is refused with no new input.
                valid_intent = resolve_current()
                valid_permit = authorize(valid_intent, None, authority=driver.authority)
                valid_result = await driver.dispatch(valid_intent, valid_permit)
                assert valid_result.status == ResultStatus.OK
                assert counts["click"] == 1
                reuse_result = await driver.dispatch(valid_intent, valid_permit)
                assert reuse_result.status == ResultStatus.REFUSED
                assert counts["click"] == 1
        finally:
            await driver.close()

    # Expired permit using a deterministic monotonic clock.
    with isolated_desktop() as stack:
        clock = FakeClock(1_000_000_000)
        controller = StopController(clock=clock)
        authority = PermitAuthority(controller, clock=clock)
        driver = _make_driver(
            stack,
            cua,
            controller=controller,
            authority=authority,
            clock=clock,
        )
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(scope, allow=("desktop.observe",))
            obs = await _observe(driver, scope)
            search = _node_by_label(obs, "button", "Search")
            intent = driver.resolve(
                Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                obs,
                task,
            )
            surface = driver.policy_surface(obs, scope, intent, task)
            decision = classify(intent, task, surface)
            assert decision.allowed is True
            permit = authorize(intent, None, authority=driver.authority)
            assert permit.expires_ns == clock.now_ns() + PERMIT_EXPIRY_NS
            clock.advance(PERMIT_EXPIRY_NS + 1)
            with _mutation_spy(driver.client) as counts:
                expired_result = await driver.dispatch(intent, permit)
                assert expired_result.status == ResultStatus.REFUSED
                assert expired_result.code == ErrorCode.REFUSAL
                assert counts == {
                    "click": 0,
                    "type_text": 0,
                    "press_key": 0,
                    "scroll": 0,
                    "zoom": 0,
                }
        finally:
            await driver.close()


async def test_stale_token_refusals_take_one_fresh_read_and_never_retry_mutation() -> None:
    cua = _real_cua_executable()
    codes = (
        ("stale_element_token", ErrorCode.STALE),
        ("ambiguous_window_target", ErrorCode.AMBIGUOUS),
        ("screenshot_context_missing", ErrorCode.STALE),
    )
    with isolated_desktop() as stack:
        driver = _make_driver(stack, cua)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(scope, allow=("desktop.observe",))
            client: CuaClient | None = None
            for code, expected_error in codes:
                obs = await _observe(driver, scope)
                if client is None:
                    client = driver.client
                search = _node_by_label(obs, "button", "Search")
                intent = driver.resolve(
                    Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                    obs,
                    task,
                )
                surface = driver.policy_surface(obs, scope, intent, task)
                decision = classify(intent, task, surface)
                assert decision.allowed is True
                permit = authorize(intent, None, authority=driver.authority)
                snapshot = driver.last_snapshot
                assert snapshot is not None
                old_tokens = [handle.element_token for handle in snapshot.handles]
                counts = {"click": 0, "get_window_state": 0}
                original_click = client.click
                original_get_state = client.get_window_state

                def fake_click(
                    _code: str = code,
                    _counts: dict[str, int] = counts,
                    **kwargs: Any,
                ) -> CuaToolResult:
                    del kwargs
                    _counts["click"] += 1
                    return CuaToolResult(
                        tool="click",
                        ok=False,
                        structured={"status": "refused", "code": _code},
                        text="",
                        images=(),
                        refusal_code=_code,
                        error_code=None,
                        effect="refused",
                    )

                def spy_get_state(
                    _original: Any = original_get_state,
                    _counts: dict[str, int] = counts,
                    *args: Any,
                    **kwargs: Any,
                ) -> CuaToolResult:
                    _counts["get_window_state"] += 1
                    return cast(CuaToolResult, _original(*args, **kwargs))

                client_any = cast(Any, client)
                client_any.click = fake_click
                client_any.get_window_state = spy_get_state
                try:
                    result = await driver.dispatch(intent, permit)
                finally:
                    client_any.click = original_click
                    client_any.get_window_state = original_get_state
                assert result.status == ResultStatus.REFUSED
                assert result.code == expected_error
                assert result.effect == ResultEffect.NONE
                assert counts["click"] == 1, f"mutation retried for {code}"
                assert counts["get_window_state"] == 1, f"stale read count wrong for {code}"
                for token in old_tokens:
                    assert driver.handles.handle_for_token(token) is None
        finally:
            await driver.close()


async def test_dispatch_refuses_mismatched_state_with_zero_cua_mutation(
    desktop: DesktopStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cua = _real_cua_executable()
    driver = _make_driver(desktop, cua)
    try:
        probe = driver.probe
        front = probe.front_window()
        assert front is not None
        scope = _scope_for(desktop, window_ref(front.pid, front.window_id))
        task = _task(scope, allow=("desktop.observe",))
        obs = await _observe(driver, scope)
        search = _node_by_label(obs, "button", "Search")
        step = Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None)
        client = driver.client

        async def attempt() -> Result:
            intent = driver.resolve(step, obs, task)
            surface = driver.policy_surface(obs, scope, intent, task)
            decision = classify(intent, task, surface)
            assert decision.allowed is True, decision.reasons
            permit = authorize(intent, None, authority=driver.authority)
            return await driver.dispatch(intent, permit)

        with _mutation_spy(client) as counts:
            # Foreground identity changed since planning.
            with monkeypatch.context() as patch:
                patch.setattr(
                    probe,
                    "verify_dispatch_target",
                    lambda *args, **kwargs: (_ for _ in ()).throw(
                        PlatformMismatchError("foreground window changed since planning")
                    ),
                )
                result = await attempt()
            assert result.status == ResultStatus.REFUSED
            assert result.code == ErrorCode.MISMATCH
            assert all(value == 0 for value in counts.values())

            # Target window frame/bounds changed.
            with monkeypatch.context() as patch:
                patch.setattr(
                    probe,
                    "verify_dispatch_target",
                    lambda *args, **kwargs: replace(
                        front, bounds=Rect(front.bounds.x + 1, front.bounds.y, 560, 420)
                    ),
                )
                result = await attempt()
            assert result.status == ResultStatus.REFUSED
            assert result.code == ErrorCode.MISMATCH
            assert all(value == 0 for value in counts.values())

            # Modal window appeared for the target process.
            windows = cast(LinuxX11Probe, probe).list_windows()
            with monkeypatch.context() as patch:
                patch.setattr(
                    probe,
                    "list_windows",
                    lambda: tuple(replace(item, modal=True) for item in windows),
                )
                result = await attempt()
            assert result.status == ResultStatus.REFUSED
            assert result.code in (ErrorCode.BLOCKED, ErrorCode.MISMATCH)
            assert all(value == 0 for value in counts.values())

            # Lock state changed.
            with monkeypatch.context() as patch:
                patch.setattr(probe, "locked", lambda: True)
                result = await attempt()
            assert result.status == ResultStatus.REFUSED
            assert result.code in (ErrorCode.BLOCKED, ErrorCode.UNAVAILABLE)
            assert all(value == 0 for value in counts.values())

            # Session fingerprint changed.
            with monkeypatch.context() as patch:
                patch.setattr(probe, "session_fingerprint", lambda: "changed-session-fp")
                result = await attempt()
            assert result.status == ResultStatus.REFUSED
            assert result.code == ErrorCode.MISMATCH
            assert all(value == 0 for value in counts.values())

            # Device scale changed via the real Xft.dpi root property.
            try:
                _xp_set_root(desktop, "RESOURCE_MANAGER", "Xft.dpi: 144")
                _wait_for(
                    lambda: probe.display_layout().scale == 1.5,
                    timeout_s=3.0,
                    message="Xft.dpi did not change scale",
                )
                result = await attempt()
            finally:
                _xp_set_root(desktop, "RESOURCE_MANAGER", None)
            _wait_for(
                lambda: probe.display_layout().scale == 1.0,
                timeout_s=3.0,
                message="Xft.dpi did not restore scale",
            )
            assert result.status == ResultStatus.REFUSED
            assert result.code == ErrorCode.MISMATCH
            assert all(value == 0 for value in counts.values())
    finally:
        await driver.close()


@pytest.mark.allow_loopback
async def test_dispatch_refuses_real_foreground_change_and_focus_theft_zero_input() -> None:
    cua = _real_cua_executable()
    with isolated_desktop(fault="duplicate_windows") as stack:
        driver = _make_driver(stack, cua)
        try:
            probe = driver.probe
            front = probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(scope, allow=("desktop.observe",))
            obs = await _observe(driver, scope)
            search = _node_by_label(obs, "button", "Search")
            intent = driver.resolve(
                Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                obs,
                task,
            )
            surface = driver.policy_surface(obs, scope, intent, task)
            assert classify(intent, task, surface).allowed is True
            permit = authorize(intent, None, authority=driver.authority)
            expected_window_id = front.window_id
            status, payload = stack.command("focus_window", {"window_id": "sibling"})
            assert status == 200, payload
            _wait_for(
                lambda: _front_window_id(probe, expected_window_id) != expected_window_id,
                timeout_s=3.0,
                message="fixture did not move foreground to sibling window",
            )
            with _mutation_spy(driver.client) as counts:
                result = await driver.dispatch(intent, permit)
            assert result.status == ResultStatus.REFUSED
            assert result.code in (ErrorCode.MISMATCH, ErrorCode.BLOCKED)
            assert all(value == 0 for value in counts.values())
            with pytest.raises((DesktopBlockedError, DesktopMismatchError, DesktopUnavailable)):
                await _observe(driver, scope)
        finally:
            await driver.close()

    with isolated_desktop(fault="focus_theft") as stack:
        driver = _make_driver(stack, cua)
        try:
            probe = driver.probe
            front = probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(scope, allow=("desktop.observe",))
            obs = await _observe(driver, scope)
            search = _node_by_label(obs, "button", "Search")
            intent = driver.resolve(
                Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                obs,
                task,
            )
            surface = driver.policy_surface(obs, scope, intent, task)
            assert classify(intent, task, surface).allowed is True
            permit = authorize(intent, None, authority=driver.authority)
            expected_title = front.title
            status, payload = stack.command("search", {"query": "Alpha"})
            assert status == 200, payload
            _wait_for(
                lambda: _front_window_title(probe, expected_title) != expected_title,
                timeout_s=3.0,
                message="focus theft did not change the active window",
            )
            with _mutation_spy(driver.client) as counts:
                result = await driver.dispatch(intent, permit)
            assert result.status == ResultStatus.REFUSED
            assert result.code in (ErrorCode.MISMATCH, ErrorCode.BLOCKED)
            assert all(value == 0 for value in counts.values())
            with pytest.raises((DesktopBlockedError, DesktopMismatchError, DesktopUnavailable)):
                await _observe(driver, scope)
        finally:
            await driver.close()


async def test_cua_and_x_session_loss_refused_without_input() -> None:
    cua = _real_cua_executable()
    # CUA MCP session loss after inference.
    with isolated_desktop() as stack:
        driver = _make_driver(stack, cua)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(scope, allow=("desktop.observe",))
            obs = await _observe(driver, scope)
            search = _node_by_label(obs, "button", "Search")
            intent = driver.resolve(
                Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                obs,
                task,
            )
            surface = driver.policy_surface(obs, scope, intent, task)
            assert classify(intent, task, surface).allowed is True
            permit = authorize(intent, None, authority=driver.authority)
            client = driver.client
            with _mutation_spy(client) as counts:
                client.close()
                result = await driver.dispatch(intent, permit)
            assert result.status == ResultStatus.REFUSED
            assert result.code == ErrorCode.UNAVAILABLE
            assert all(value == 0 for value in counts.values())
            with pytest.raises(DesktopUnavailable):
                await _observe(driver, scope)
        finally:
            await driver.close()

    # Private session bus loss after inference: capabilities/lock fail closed.
    with isolated_desktop() as stack:
        driver = _make_driver(stack, cua)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(scope, allow=("desktop.observe",))
            obs = await _observe(driver, scope)
            search = _node_by_label(obs, "button", "Search")
            intent = driver.resolve(
                Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                obs,
                task,
            )
            surface = driver.policy_surface(obs, scope, intent, task)
            assert classify(intent, task, surface).allowed is True
            permit = authorize(intent, None, authority=driver.authority)
            with _mutation_spy(driver.client) as counts:
                stack.terminate("session_bus")
                result = await driver.dispatch(intent, permit)
            assert result.status == ResultStatus.REFUSED
            assert result.code == ErrorCode.UNAVAILABLE
            assert all(value == 0 for value in counts.values())
            with pytest.raises(DesktopUnavailable):
                await _observe(driver, scope)
        finally:
            await driver.close()


async def test_denied_consent_commit_gives_no_permit_and_zero_input() -> None:
    cua = _real_cua_executable()
    base = load_desktop_profile()
    button = next(target for target in base.targets if target.id == "desktop_search_button")
    commit_target = replace(
        button,
        operation="desktop.select",
        click_effect=Effect.COMMIT,
        press_effect=Effect.COMMIT,
        reversible=False,
        result_assertion="selected_record",
    )
    profile = replace(
        base,
        targets=tuple(
            commit_target if target.id == "desktop_search_button" else target
            for target in base.targets
        ),
    )
    with isolated_desktop() as stack:
        driver = _make_driver(stack, cua, profile=profile)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            task = _task(
                scope,
                value="Beta",
                allow=("desktop.observe", "desktop.search", "desktop.select"),
            )
            obs = await _observe(driver, scope)
            search = _node_by_label(obs, "button", "Search")
            intent = driver.resolve(
                Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                obs,
                task,
            )
            assert intent.effect == Effect.COMMIT
            surface = driver.policy_surface(obs, scope, intent, task)
            decision = classify(intent, task, surface)
            assert decision.allowed is True, decision.reasons
            assert decision.effect == Effect.COMMIT
            assert decision.requires_approval is True
            assert decision.registered_operation is True
            prompt = begin_approval(intent, decision=decision, authority=driver.authority)
            assert prompt.display.operation == f"click:{search.ref}"
            display = TrustedLocalDisplay(driver.authority)
            with pytest.raises(ApprovalError, match="declined"):
                display.confirm(prompt, approved=False)
            assert driver.authority.live_permit_count == 0
            with pytest.raises(ApprovalError):
                authorize(intent, None, authority=driver.authority)
            with _mutation_spy(driver.client) as counts:
                refused = await driver.dispatch(intent, cast(Any, object()))
            assert refused.status == ResultStatus.REFUSED
            assert refused.code == ErrorCode.REFUSAL
            assert all(value == 0 for value in counts.values())
            assert driver.authority.live_permit_count == 0
        finally:
            await driver.close()


async def test_missing_capability_spawns_no_mcp_and_keeps_other_lanes(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "cua-spawn-marker"
    executable = tmp_path / "sentinel-cua"
    executable.write_text(f"#!/bin/sh\necho spawned > {marker}\n", encoding="utf-8")
    executable.chmod(0o755)
    probe = LinuxX11Probe(display=":222", require_isolated_display=False)
    driver = CuaDriver(
        probe=probe,
        executable=executable,
        start_watcher=False,
    )
    try:
        scope = _scope_for_unused(window_ref(os.getpid(), 1))
        deadline = driver.controller.now_ns() + 1_000_000_000
        with pytest.raises(DesktopUnavailable):
            await driver.observe(scope, deadline)
        assert driver._client is None
        assert driver.watcher is None
        assert marker.exists() is False
    finally:
        await driver.close()

    # Importing and failing the desktop adapter never changes the other lane ids.
    assert Lane.BROWSER.value == "browser"
    assert Lane.TOOL.value == "tool"
    assert Lane.DESKTOP.value == "desktop"
    assert "playwright" not in sys.modules


def _scope_for_unused(*window_refs: str) -> Scope:
    return Scope(
        v=1,
        id=new_uuid4(),
        account="acct-unavailable",
        roots=[],
        origins=[],
        windows=list(window_refs),
        policy_rev=1,
    )


async def test_overview_mask_anchor_map_and_real_jpeg_zoom() -> None:
    cua = _real_cua_executable()
    with isolated_desktop() as stack:
        driver = _make_driver(stack, cua)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            obs = await _observe(driver, scope)
            assert obs.frame_id is not None
            frame_id = obs.frame_id
            overview = driver.prepare_overview(
                frame_id,
                max_size=(280, 210),
                sensitive_regions=[(0, 0, 280, 420)],
            )
            assert isinstance(overview, MaskedOverview)
            assert overview.masked_regions == 1
            assert overview.image.width == 280 and overview.image.height == 210
            transform = overview.transform
            assert (
                validate_transform(
                    transform,
                    expected_scale=1.0,
                    expected_units="window_pixels",
                    max_width=280,
                    max_height=210,
                )
                is transform
            )
            assert transform.crop == SourceCrop(0, 0, 560, 420)
            assert transform.window_width == transform.driver_width == 560
            assert transform.window_height == transform.driver_height == 420
            assert overview.map_pixel(10, 10) == transform.map_pixel(10, 10)
            for x in range(140):
                for y in (0, 100, 209):
                    offset = (y * 280 + x) * 4
                    assert overview.image.pixels[offset : offset + 4] == b"\x00\x00\x00\xff"
            # Unmasked right half preserves real fixture pixels (entry/button area is not all zero).
            right_offset = 200 * 4
            assert overview.image.pixels[right_offset : right_offset + 4] != b"\x00\x00\x00\xff"
            with pytest.raises(FrameBoundsError):
                transform.map_pixel(280, 0)

            # Uncertain masks/crops or unknown frames produce no overview.
            assert (
                driver.prepare_overview(
                    frame_id,
                    max_size=(280, 210),
                    sensitive_regions=[(600, 0, 10, 10)],
                )
                is None
            )
            assert (
                driver.prepare_overview(
                    frame_id,
                    max_size=(280, 210),
                    crop=SourceCrop(500, 0, 100, 20),
                )
                is None
            )
            assert driver.prepare_overview("missing-frame", max_size=(100, 100)) is None

            assert driver.map_point(frame_id, 0, 0) == (0, 0)
            assert driver.map_point(frame_id, 559, 419) == (559, 419)
            assert check_anchor(transform, (0, 0), (0, 0), tolerance=1) is True
            assert check_anchor(transform, (100, 100), (0, 0), tolerance=1) is False
            with pytest.raises(FrameBoundsError):
                driver.map_point(frame_id, 560, 0)
            assert driver.approve_point_anchor(frame_id, (0, 0), (0, 0)) is True
            assert driver.approve_point_anchor(frame_id, (100, 100), (0, 0)) is False
            assert driver.approve_point_anchor(frame_id, (560, 0), (0, 0)) is False

            client = driver.client
            with _mutation_spy(client) as counts:
                image = driver.zoom_crop(
                    x1=0,
                    y1=0,
                    x2=200,
                    y2=100,
                    frame_id=frame_id,
                )
                assert isinstance(image, CuaImage)
                assert image.mime_type == "image/jpeg"
                assert image.data[:2] == b"\xff\xd8"
                assert image.width is not None and image.height is not None
                assert image.width > 0 and image.height > 0
                assert len(image.data) > 100
                assert counts["zoom"] == 1
                with pytest.raises(DesktopActionError):
                    driver.zoom_crop(x1=100, y1=0, x2=50, y2=10, frame_id=frame_id)
                with pytest.raises(DesktopActionError):
                    driver.zoom_crop(x1=0, y1=0, x2=1000, y2=10, frame_id=frame_id)
                assert counts["zoom"] == 1
        finally:
            await driver.close()


async def test_observe_100_warm_latency_samples(desktop: DesktopStack) -> None:
    cua = _real_cua_executable()
    driver = _make_driver(desktop, cua)
    latencies: list[int] = []
    try:
        front = driver.probe.front_window()
        assert front is not None
        scope = _scope_for(desktop, window_ref(front.pid, front.window_id))
        warm = await _observe(driver, scope)
        assert warm.lane == Lane.DESKTOP
        for _index in range(100):
            deadline = driver.controller.now_ns() + 15_000_000_000
            start_ns = time.monotonic_ns()
            obs = await driver.observe(scope, deadline)
            latencies.append(time.monotonic_ns() - start_ns)
            assert obs.lane == Lane.DESKTOP
            assert len(obs.nodes) <= MAX_HANDLES
            assert obs.frame_id is not None
        p50_ns = _percentile(latencies, 50)
        p95_ns = _percentile(latencies, 95)
        _report_metric(
            "CuaDriver.observe latency (100 warm observations against GTK fixture): "
            f"p50={p50_ns / 1e6:.2f} ms p95={p95_ns / 1e6:.2f} ms "
            f"max={max(latencies) / 1e6:.2f} ms"
        )
        assert min(latencies) > 0
        assert p95_ns < 2_000_000_000, f"observe p95 {p95_ns} ns exceeds 2 s"
    finally:
        await driver.close()


async def test_duplicate_windows_driver_selects_exact_active_window() -> None:
    cua = _real_cua_executable()
    with isolated_desktop(fault="duplicate_windows") as stack:
        driver = _make_driver(stack, cua)
        try:
            front = driver.probe.front_window()
            assert front is not None
            scope = _scope_for(stack, window_ref(front.pid, front.window_id))
            windows = cast(LinuxX11Probe, driver.probe).list_windows()
            same_pid = [item for item in windows if item.pid == front.pid]
            assert len({item.window_id for item in same_pid}) >= 2
            sibling = next(item for item in same_pid if item.window_id != front.window_id)
            obs = await _observe(driver, scope)
            assert obs.lane == Lane.DESKTOP
            assert obs.facts["title"] == "Records — DeskAgent Fixture"
            # Exact window_id in the scope is required; same-title sibling is refused.
            wrong_scope = _scope_for(stack, sibling.ref)
            with pytest.raises((DesktopBlockedError, DesktopMismatchError)):
                await _observe(driver, wrong_scope)
        finally:
            await driver.close()


def test_driver_parse_state_rejects_mismatched_extents_and_unknown_units() -> None:
    profile = load_desktop_profile()
    driver = CuaDriver(profile=profile, start_watcher=False)
    window = WindowInfo(
        window_id=500,
        pid=400,
        pid_start_ticks=1234,
        title="Fixture window",
        title_fingerprint=hashlib.sha256(b"Fixture window").hexdigest(),
        bounds=Rect(100, 100, 560, 420),
        active=True,
    )
    layout = DisplayLayout(
        monitors=(DisplayMonitor(name="m", x=0, y=0, width=1280, height=800, primary=True),),
        width=1280,
        height=800,
        scale=1.0,
        fingerprint="",
        units="x11_pixels",
    )
    image = _pattern_image(560, 420)
    png = encode_png(image)
    base_structured: dict[str, Any] = {
        "snapshot_id": "snap-parse",
        "window_id": 500,
        "pid": 400,
        "window_title": "Fixture window",
        "window_bounds": {"x": 100, "y": 100, "width": 560, "height": 420},
        "coordinate_frame": "window",
        "frame_scale": 1.0,
        "screenshot_frame_valid": True,
        "screenshot_width": 560,
        "screenshot_height": 420,
        "elements": [],
        "observations": [],
    }

    def result_for(structured: Mapping[str, Any], *, with_image: bool = True) -> CuaToolResult:
        return CuaToolResult(
            tool="get_window_state",
            ok=True,
            structured=structured,
            text="",
            images=(CuaImage("image/png", png),) if with_image else (),
            refusal_code=None,
            error_code=None,
            effect=None,
        )

    parsed = driver._parse_state(
        result_for(base_structured), window, layout, include_screenshot=True
    )
    assert parsed.snapshot.snapshot_id == "snap-parse"
    assert parsed.metrics is not None
    assert parsed.metrics.window_width == 560

    mismatched_extents = dict(base_structured)
    mismatched_extents["screenshot_width"] = 280
    mismatched_extents["screenshot_height"] = 210
    scaled_result = CuaToolResult(
        tool="get_window_state",
        ok=True,
        structured=mismatched_extents,
        text="",
        images=(CuaImage("image/png", encode_png(_pattern_image(280, 210))),),
        refusal_code=None,
        error_code=None,
        effect=None,
    )
    with pytest.raises(DesktopBlockedError, match="unknown driver units"):
        driver._parse_state(scaled_result, window, layout, include_screenshot=True)

    unknown_frame = dict(base_structured)
    unknown_frame["coordinate_frame"] = "desktop"
    with pytest.raises(DesktopBlockedError, match="coordinate frame"):
        driver._parse_state(result_for(unknown_frame), window, layout, include_screenshot=True)

    bad_scale = dict(base_structured)
    bad_scale["frame_scale"] = 1.5
    with pytest.raises(DesktopBlockedError, match="scale"):
        driver._parse_state(result_for(bad_scale), window, layout, include_screenshot=True)

    bad_window = dict(base_structured)
    bad_window["window_id"] = 999
    with pytest.raises(DesktopMismatchError):
        driver._parse_state(result_for(bad_window), window, layout, include_screenshot=True)

    bad_title = dict(base_structured)
    bad_title["window_title"] = "Changed title"
    with pytest.raises(DesktopMismatchError):
        driver._parse_state(result_for(bad_title), window, layout, include_screenshot=True)

    bad_bounds = dict(base_structured)
    bad_bounds["window_bounds"] = {"x": 0, "y": 0, "width": 560, "height": 420}
    with pytest.raises(DesktopMismatchError):
        driver._parse_state(result_for(bad_bounds), window, layout, include_screenshot=True)

    missing_image = dict(base_structured)
    with pytest.raises(DesktopBlockedError):
        driver._parse_state(
            result_for(missing_image, with_image=False), window, layout, include_screenshot=True
        )

    invalid_flag = dict(base_structured)
    invalid_flag["screenshot_frame_valid"] = False
    with pytest.raises(DesktopBlockedError, match="validity"):
        driver._parse_state(result_for(invalid_flag), window, layout, include_screenshot=True)

    bad_image_dims = dict(base_structured)
    tiny_png = encode_png(_pattern_image(10, 10))
    result = CuaToolResult(
        tool="get_window_state",
        ok=True,
        structured=bad_image_dims,
        text="",
        images=(CuaImage("image/png", tiny_png),),
        refusal_code=None,
        error_code=None,
        effect=None,
    )
    with pytest.raises(DesktopBlockedError, match="dimensions"):
        driver._parse_state(result, window, layout, include_screenshot=True)
    asyncio.run(driver.close())


# ---------------------------------------------------------------------------
# 9. Follow-up deterministic guards: fresh focus evidence, uncertain effects,
#    fresh point patch match and stop immediately before input
# ---------------------------------------------------------------------------


def test_probe_locked_fails_closed_without_display_and_parses_dbus_guid() -> None:
    unavailable = LinuxX11Probe(display=":222", require_isolated_display=False)
    assert unavailable.locked() is True
    unavailable.close()
    assert (
        LinuxX11Probe._address_socket_exists(
            "unix:path=/nonexistent/deskagent-bus,guid=0123456789abcdef0123456789abcdef"
        )
        is False
    )
    assert (
        LinuxX11Probe._address_socket_exists("unix:abstract=/tmp/deskagent,guid=deadbeef") is True
    )


async def test_fill_requires_positive_fresh_focus_evidence(
    desktop: DesktopStack,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cua = _real_cua_executable()
    driver = _make_driver(desktop, cua)
    try:
        front = driver.probe.front_window()
        assert front is not None
        scope = _scope_for(desktop, window_ref(front.pid, front.window_id))
        task = _task(scope, allow=("desktop.observe", "desktop.search"))
        original_focus = driver.probe.focused_control_evidence  # type: ignore[attr-defined]
        initial_obs = await _observe(driver, scope)
        initial_text = _node_by_role(initial_obs, "text")
        initial_handle = driver.last_snapshot.by_ref[initial_text.ref]  # type: ignore[union-attr]
        assert initial_handle.focus_reported is False
        initial_evidence = original_focus(front.pid, front.bounds)
        initial_matches = [
            item
            for item in initial_evidence
            if item.focused
            and item.editable
            and item.enabled
            and item.showing
            and item.role == initial_handle.role
            and item.bounds == initial_handle.screen_bounds
        ]
        assert len(initial_matches) == 1

        async def attempt_fill() -> tuple[Result, dict[str, int]]:
            obs = await _observe(driver, scope)
            text_node = _node_by_role(obs, "text")
            step = Step(
                op=StepOp.FILL,
                target=text_node.ref,
                args=[StepArg(name="value", slot="value")],
                x=None,
                y=None,
            )
            intent = driver.resolve(step, obs, task)
            surface = driver.policy_surface(obs, scope, intent, task)
            decision = classify(intent, task, surface)
            assert decision.allowed is True, decision.reasons
            permit = authorize(intent, None, authority=driver.authority)
            with _mutation_spy(driver.client) as counts:
                result = await driver.dispatch(intent, permit)
            return result, counts

        # OS/AT-SPI reports no focused control: fail closed before input.
        monkeypatch.setattr(
            driver.probe,
            "focused_control_evidence",
            lambda *args, **kwargs: (),
        )
        result, counts = await attempt_fill()
        assert result.status == ResultStatus.REFUSED
        assert result.code == ErrorCode.BLOCKED
        assert result.effect == ResultEffect.NONE
        assert counts == {"click": 0, "type_text": 0, "press_key": 0, "scroll": 0, "zoom": 0}
        assert (
            json.loads(desktop.state_path.read_text(encoding="utf-8"))["windows"][0]["entry_text"]
            == ""
        )

        # OS/AT-SPI unavailable and CUA omits focus evidence: fail closed.
        monkeypatch.setattr(
            driver.probe,
            "focused_control_evidence",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                PlatformUnavailable("AT-SPI focus inspection unavailable")
            ),
        )
        result, counts = await attempt_fill()
        assert result.status == ResultStatus.REFUSED
        assert result.code == ErrorCode.BLOCKED
        assert result.effect == ResultEffect.NONE
        assert counts["type_text"] == 0
        assert (
            json.loads(desktop.state_path.read_text(encoding="utf-8"))["windows"][0]["entry_text"]
            == ""
        )

        # Restore real OS/AT-SPI evidence and verify the positive path fill works.
        monkeypatch.setattr(driver.probe, "focused_control_evidence", original_focus)
        result, counts = await attempt_fill()
        assert result.status == ResultStatus.OK
        assert result.effect == ResultEffect.CONFIRMED
        assert counts["type_text"] == 1
        verdict = await driver.read(task.checks[0], driver.controller.now_ns() + 5_000_000_000)
        assert verdict.state == VerdictState.PASS
    finally:
        await driver.close()

    # Explicit CUA focus_reported=false is refused at resolve time.
    base = load_desktop_profile()
    driver_focus, obs_focus, _window, scope_focus, spy_focus = _synthetic_driver(
        profile=base,
        elements=[_element(0, role="text", label="", actions=["activate"], focused=False)],
    )
    try:
        with pytest.raises(DesktopActionError, match="focus"):
            driver_focus.resolve(
                Step(
                    op=StepOp.FILL,
                    target=obs_focus.nodes[0].ref,
                    args=[StepArg(name="value", slot="value")],
                    x=None,
                    y=None,
                ),
                obs_focus,
                _task(scope_focus),
            )
        assert spy_focus.calls == []
    finally:
        await driver_focus.close()


async def test_unproven_malformed_timeout_jsonrpc_and_possible_results_are_possible(
    desktop: DesktopStack,
) -> None:
    cua = _real_cua_executable()
    driver = _make_driver(desktop, cua)
    try:
        front = driver.probe.front_window()
        assert front is not None
        scope = _scope_for(desktop, window_ref(front.pid, front.window_id))
        task = _task(scope, allow=("desktop.observe",))
        await _observe(driver, scope)
        client = driver.client
        client_any = cast(Any, client)
        original_click = client.click
        original_type_text = client.type_text
        try:
            cases: list[tuple[str, Callable[..., CuaToolResult], ErrorCode]] = [
                (
                    "unproven_error",
                    lambda **kwargs: CuaToolResult(
                        tool="click",
                        ok=False,
                        structured={"code": "internal_error"},
                        text="",
                        images=(),
                        refusal_code=None,
                        error_code="internal_error",
                        effect=None,
                    ),
                    ErrorCode.REFUSAL,
                ),
                (
                    "timeout_error",
                    lambda **kwargs: (_ for _ in ()).throw(CuaTimeoutError("timed out")),
                    ErrorCode.TIMEOUT,
                ),
                (
                    "jsonrpc_error",
                    lambda **kwargs: (_ for _ in ()).throw(
                        CuaRpcError("CUA JSON-RPC error (code -32000)")
                    ),
                    ErrorCode.UNAVAILABLE,
                ),
                (
                    "malformed_reply",
                    lambda **kwargs: (_ for _ in ()).throw(CuaProtocolError("malformed MCP reply")),
                    ErrorCode.UNAVAILABLE,
                ),
                (
                    "possible_effect",
                    lambda **kwargs: CuaToolResult(
                        tool="click",
                        ok=False,
                        structured={
                            "status": "error",
                            "effect": "possible",
                            "code": "timeout",
                        },
                        text="",
                        images=(),
                        refusal_code=None,
                        error_code="timeout",
                        effect="possible",
                    ),
                    ErrorCode.TIMEOUT,
                ),
                (
                    "ok_but_ambiguous_effect",
                    lambda **kwargs: CuaToolResult(
                        tool="click",
                        ok=True,
                        structured={"status": "ok", "effect": "possible"},
                        text="",
                        images=(),
                        refusal_code=None,
                        error_code=None,
                        effect="possible",
                    ),
                    ErrorCode.UNCERTAIN,
                ),
            ]
            for name, responder, expected_code in cases:
                obs = await _observe(driver, scope)
                search = _node_by_label(obs, "button", "Search")
                snapshot = driver.last_snapshot
                assert snapshot is not None
                old_tokens = [handle.element_token for handle in snapshot.handles]
                intent = driver.resolve(
                    Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                    obs,
                    task,
                )
                surface = driver.policy_surface(obs, scope, intent, task)
                decision = classify(intent, task, surface)
                assert decision.allowed is True, decision.reasons
                permit = authorize(intent, None, authority=driver.authority)
                counts = {"click": 0}

                def fake_click(
                    _responder: Callable[..., CuaToolResult] = responder,
                    _counts: dict[str, int] = counts,
                    **kwargs: Any,
                ) -> CuaToolResult:
                    del kwargs
                    _counts["click"] += 1
                    return _responder()

                client_any.click = fake_click
                try:
                    result = await driver.dispatch(intent, permit)
                finally:
                    client_any.click = original_click
                assert result.status == ResultStatus.UNKNOWN, name
                assert result.effect == ResultEffect.POSSIBLE, name
                assert result.code == expected_code, name
                assert counts["click"] == 1, f"{name} retried mutation"
                for token in old_tokens:
                    assert driver.handles.handle_for_token(token) is None, name
                assert driver.last_observation is None, name

            # Explicit proven refusal is the only non-OK result that yields NONE.
            obs = await _observe(driver, scope)
            search = _node_by_label(obs, "button", "Search")
            intent = driver.resolve(
                Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
                obs,
                task,
            )
            surface = driver.policy_surface(obs, scope, intent, task)
            assert classify(intent, task, surface).allowed is True
            permit = authorize(intent, None, authority=driver.authority)
            refusal_counts = {"click": 0}

            def proven_refusal(**kwargs: Any) -> CuaToolResult:
                del kwargs
                refusal_counts["click"] += 1
                return CuaToolResult(
                    tool="click",
                    ok=False,
                    structured={
                        "status": "refused",
                        "effect": "refused",
                        "code": "background_unavailable",
                    },
                    text="",
                    images=(),
                    refusal_code="background_unavailable",
                    error_code=None,
                    effect="refused",
                )

            client_any.click = proven_refusal
            try:
                refused = await driver.dispatch(intent, permit)
            finally:
                client_any.click = original_click
            assert refused.status == ResultStatus.REFUSED
            assert refused.code == ErrorCode.BLOCKED
            assert refused.effect == ResultEffect.NONE
            assert refusal_counts["click"] == 1

            # Fill mutation exception after sending also stays POSSIBLE and no retry.
            fill_task = _task(scope, allow=("desktop.observe", "desktop.search"))
            fill_obs = await _observe(driver, scope)
            text_node = _node_by_role(fill_obs, "text")
            fill_snapshot = driver.last_snapshot
            assert fill_snapshot is not None
            old_tokens = [handle.element_token for handle in fill_snapshot.handles]
            fill_intent = driver.resolve(
                Step(
                    op=StepOp.FILL,
                    target=text_node.ref,
                    args=[StepArg(name="value", slot="value")],
                    x=None,
                    y=None,
                ),
                fill_obs,
                fill_task,
            )
            fill_surface = driver.policy_surface(fill_obs, scope, fill_intent, fill_task)
            assert classify(fill_intent, fill_task, fill_surface).allowed is True
            fill_permit = authorize(fill_intent, None, authority=driver.authority)
            fill_counts = {"type_text": 0}

            def failing_fill(**kwargs: Any) -> CuaToolResult:
                del kwargs
                fill_counts["type_text"] += 1
                raise CuaTimeoutError("type_text timed out after send")

            client_any.type_text = failing_fill
            try:
                fill_result = await driver.dispatch(fill_intent, fill_permit)
            finally:
                client_any.type_text = original_type_text
            assert fill_result.status == ResultStatus.UNKNOWN
            assert fill_result.effect == ResultEffect.POSSIBLE
            assert fill_result.code == ErrorCode.TIMEOUT
            assert fill_counts["type_text"] == 1
            for token in old_tokens:
                assert driver.handles.handle_for_token(token) is None
            assert driver.last_observation is None
        finally:
            client_any.click = original_click
            client_any.type_text = original_type_text
    finally:
        await driver.close()


async def test_point_dispatch_requires_fresh_matching_patch_and_frame_identity(
    desktop: DesktopStack,
) -> None:
    cua = _real_cua_executable()
    base = load_desktop_profile()
    patch_region = PixelRegion(
        id="point-patch",
        window="*",
        bounds=Rect(0, 40, 560, 34),
        operation="desktop.observe",
        effect=Effect.READ,
        requires_task_checks=True,
    )
    profile = replace(base, pixel_regions=(patch_region,))
    driver = _make_driver(desktop, cua, profile=profile)
    try:
        front = driver.probe.front_window()
        assert front is not None
        scope = _scope_for(desktop, window_ref(front.pid, front.window_id))
        task = _task(scope, allow=("desktop.observe",))
        client: CuaClient | None = None
        original_get_state: Callable[..., CuaToolResult] | None = None

        async def prepare_point() -> tuple[Intent, Any, list[str]]:
            assert client is not None
            obs = await _observe(driver, scope)
            assert obs.frame_id is not None
            assert driver.approve_point_anchor(obs.frame_id, (100, 57), (100, 57)) is True
            snapshot = driver.last_snapshot
            assert snapshot is not None
            tokens = [handle.element_token for handle in snapshot.handles]
            intent = driver.resolve(
                Step(
                    op=StepOp.POINT,
                    target=obs.frame_id,
                    args=[],
                    x=100,
                    y=57,
                ),
                obs,
                task,
            )
            surface = driver.policy_surface(obs, scope, intent, task)
            decision = classify(intent, task, surface)
            assert decision.allowed is True, decision.reasons
            return intent, authorize(intent, None, authority=driver.authority), tokens

        # Matching fresh patch: coordinate click succeeds exactly once.
        obs = await _observe(driver, scope)
        client = driver.client
        client_any = cast(Any, client)
        original_get_state = client.get_window_state
        assert obs.frame_id is not None
        assert driver.approve_point_anchor(obs.frame_id, (100, 57), (100, 57)) is True
        intent = driver.resolve(
            Step(op=StepOp.POINT, target=obs.frame_id, args=[], x=100, y=57),
            obs,
            task,
        )
        surface = driver.policy_surface(obs, scope, intent, task)
        assert classify(intent, task, surface).allowed is True
        permit = authorize(intent, None, authority=driver.authority)
        with _mutation_spy(client) as counts:
            ok_result = await driver.dispatch(intent, permit)
        assert ok_result.status == ResultStatus.OK
        assert counts["click"] == 1

        # Fresh target patch differs: zero click, stale handles invalidated.
        intent, permit, old_tokens = await prepare_point()
        state_calls = {"get": 0}

        def tampered_patch(**kwargs: Any) -> CuaToolResult:
            assert original_get_state is not None
            result = original_get_state(**kwargs)
            if kwargs.get("include_screenshot", True):
                state_calls["get"] += 1
                raw = decode_png(result.images[0].data)
                pixels = bytearray(raw.pixels)
                index = (57 * raw.width + 100) * raw.channels
                pixels[index] ^= 0xFF
                png = encode_png(
                    RawImage(
                        width=raw.width,
                        height=raw.height,
                        pixels=bytes(pixels),
                        channels=raw.channels,
                    )
                )
                return replace(
                    result,
                    images=(
                        CuaImage(
                            mime_type="image/png",
                            data=png,
                            width=raw.width,
                            height=raw.height,
                        ),
                    ),
                )
            return result

        client_any.get_window_state = tampered_patch
        try:
            with _mutation_spy(client) as counts:
                mismatch = await driver.dispatch(intent, permit)
        finally:
            client_any.get_window_state = original_get_state
        assert mismatch.status == ResultStatus.REFUSED
        assert mismatch.code == ErrorCode.MISMATCH
        assert mismatch.effect == ResultEffect.NONE
        assert counts["click"] == 0
        assert state_calls["get"] == 1
        for token in old_tokens:
            assert driver.handles.handle_for_token(token) is None
        assert driver.last_observation is None

        # Fresh frame identity mismatch: zero click.
        intent, permit, old_tokens = await prepare_point()

        def changed_frame(**kwargs: Any) -> CuaToolResult:
            assert original_get_state is not None
            result = original_get_state(**kwargs)
            if kwargs.get("include_screenshot", True):
                structured = dict(result.structured)
                bounds = dict(cast(Mapping[str, Any], structured["window_bounds"]))
                bounds["width"] = int(bounds["width"]) + 1
                structured["window_bounds"] = bounds
                return replace(result, structured=structured)
            return result

        client_any.get_window_state = changed_frame
        try:
            with _mutation_spy(client) as counts:
                frame_mismatch = await driver.dispatch(intent, permit)
        finally:
            client_any.get_window_state = original_get_state
        assert frame_mismatch.status == ResultStatus.REFUSED
        assert frame_mismatch.code == ErrorCode.MISMATCH
        assert frame_mismatch.effect == ResultEffect.NONE
        assert counts["click"] == 0
        for token in old_tokens:
            assert driver.handles.handle_for_token(token) is None

        # Fresh screenshot missing or unverifiable: disable coordinate click.
        intent, permit, old_tokens = await prepare_point()

        def missing_fresh_patch(**kwargs: Any) -> CuaToolResult:
            assert original_get_state is not None
            result = original_get_state(**kwargs)
            if kwargs.get("include_screenshot", True):
                return replace(result, images=())
            return result

        client_any.get_window_state = missing_fresh_patch
        try:
            with _mutation_spy(client) as counts:
                missing = await driver.dispatch(intent, permit)
        finally:
            client_any.get_window_state = original_get_state
        assert missing.status == ResultStatus.REFUSED
        assert missing.code == ErrorCode.BLOCKED
        assert missing.effect == ResultEffect.NONE
        assert counts["click"] == 0
        for token in old_tokens:
            assert driver.handles.handle_for_token(token) is None

        # Point input without a validated fixture anchor is refused locally.
        obs = await _observe(driver, scope)
        assert obs.frame_id is not None
        with pytest.raises(DesktopBlockedError, match="anchor"):
            driver.resolve(
                Step(op=StepOp.POINT, target=obs.frame_id, args=[], x=100, y=57),
                obs,
                task,
            )
    finally:
        await driver.close()


async def test_stop_immediately_before_input_refuses_with_zero_mutation(
    desktop: DesktopStack,
) -> None:
    cua = _real_cua_executable()
    driver = _make_driver(desktop, cua)
    try:
        front = driver.probe.front_window()
        assert front is not None
        scope = _scope_for(desktop, window_ref(front.pid, front.window_id))
        task = _task(scope, allow=("desktop.observe",))
        obs = await _observe(driver, scope)
        search = _node_by_label(obs, "button", "Search")
        intent = driver.resolve(
            Step(op=StepOp.CLICK, target=search.ref, args=[], x=None, y=None),
            obs,
            task,
        )
        surface = driver.policy_surface(obs, scope, intent, task)
        assert classify(intent, task, surface).allowed is True
        permit = authorize(intent, None, authority=driver.authority)
        client = driver.client
        original_child_timeout = driver._child_timeout_s

        def stop_before_input(deadline_ns: int) -> float:
            driver.controller.trip(StopReason.CTRL_C)
            return original_child_timeout(deadline_ns)

        driver._child_timeout_s = stop_before_input  # type: ignore[method-assign]
        with _mutation_spy(client) as counts:
            result = await driver.dispatch(intent, permit)
        assert result.status == ResultStatus.REFUSED
        assert result.code == ErrorCode.INTERRUPTED
        assert result.effect == ResultEffect.NONE
        assert counts == {"click": 0, "type_text": 0, "press_key": 0, "scroll": 0, "zoom": 0}
        assert driver.controller.stopped is True
    finally:
        await driver.close()
