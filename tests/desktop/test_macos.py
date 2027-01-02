"""Ticket 09 acceptance tests: native macOS host boundary, permissions, APFS.

The Linux-executable portion validates the strict host IPC and nonce handshake
over real anonymous pipes, the shared Cua Driver pin, simulated permission and
window bridge faults, Retina/Quartz coordinate mapping, the native watchdog and
priority stop, Cua lifecycle/relaunch fencing, Keychain descriptor release,
trusted approval response validation, and APFS workspace hardening.  Real Mac
hardware, signed app/fixture launches and live Accessibility/Screen Recording/
Input Monitoring checks are gated and report explicit BLOCKED skips.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import queue
import select
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from deskagent.drivers.desktop import (
    APP_BUNDLE_ID,
    CUA_APP_BUNDLE_ID,
    CUA_TEAM_ID,
    APFSContract,
    APFSWorkspaceGuard,
    ApprovalBridgeError,
    BridgeClosed,
    BridgeProtocolError,
    BridgeTimeout,
    CuaDaemonGuard,
    CuaDriver,
    CuaMacOSPin,
    CuaSessionGuard,
    CuaToolResult,
    CuaVerificationError,
    DesktopConfigurationError,
    DisplayLayout,
    DisplayMonitor,
    DraftDisabledError,
    FrameBoundsError,
    FrameTransform,
    HardenedWorkspace,
    HostMessage,
    MacApprovalRequester,
    MacHostBridge,
    MacOSProbe,
    MacOSWatchdog,
    MacSetupError,
    MacSetupSession,
    PlatformBlockedError,
    PlatformMismatchError,
    PlatformUnavailable,
    Rect,
    SnapshotGeometry,
    WindowInfo,
    appkit_to_quartz,
    authored_bridge_spec,
    decode_bridge_message,
    encode_bridge_message,
    encode_png,
    load_desktop_profile,
    probe_volume_contract,
    quartz_to_appkit,
    read_credential_descriptor,
    validate_snapshot_geometry,
    verify_application_support_root,
    verify_cua_installation,
)
from deskagent.drivers.desktop import macos as macos_module
from deskagent.drivers.desktop.cua import (
    CuaImage,
    DesktopBlockedError,
    DesktopMismatchError,
    DesktopUnavailable,
    StoredFrame,
)
from deskagent.drivers.desktop.macos import (
    collision_key,
    find_case_unicode_collisions,
    is_finder_alias,
)
from deskagent.drivers.desktop.watcher import InputWatcher
from deskagent.drivers.tools.workspace import Workspace, WorkspaceDescriptor
from deskagent.safety import (
    ApprovalDisplay,
    ApprovalPrompt,
    RawImage,
    StopController,
    StopReason,
    WatchdogUnavailable,
)

pytestmark = [pytest.mark.desktop, pytest.mark.macos]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _stopped(controller: StopController) -> bool:
    return bool(controller.stopped)


def _wait_for(predicate: Callable[[], bool], timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while not predicate() and time.monotonic() < deadline:
        time.sleep(0.005)
    return bool(predicate())


# ---------------------------------------------------------------------------
# Simulated native probe host and pipe peer
# ---------------------------------------------------------------------------


def _window_entry(
    *,
    pid: int = 4321,
    window_id: int = 77,
    title: str = "Records",
    x: int = 100,
    y: int = 120,
    width: int = 400,
    height: int = 300,
    bundle_id: str = "com.example.Records",
    bundle_path: str = "/Applications/Records.app",
    app_name: str = "Records",
    launch: int = 1_700_000_000_000_000_000,
    display_id: int = 1,
    modal: bool = False,
    secure: bool = False,
    subrole: str = "AXStandardWindow",
) -> dict[str, Any]:
    return {
        "window_id": window_id,
        "cua_window_id": window_id,
        "pid": pid,
        "cua_pid": pid,
        "pid_start_ticks": launch,
        "launch_time_ns": launch,
        "title": title,
        "bounds": {"x": x, "y": y, "width": width, "height": height},
        "bundle_id": bundle_id,
        "bundle_path": bundle_path,
        "app_name": app_name,
        "ax_role": "AXWindow",
        "subrole": subrole,
        "modal": modal,
        "active": True,
        "window_type": "dialog" if subrole == "AXDialog" else "normal",
        "is_on_screen": True,
        "display_id": display_id,
        "secure_input": secure,
        "z_index": 0,
    }


def _displays(*, extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    values = [
        {
            "id": 1,
            "name": "Built-in Retina",
            "x": 0,
            "y": 0,
            "width": 1440,
            "height": 900,
            "scale": 2.0,
            "primary": True,
            "rotation": 0,
        }
    ]
    if extra:
        values.extend(extra)
    return values


def _session(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "console_uid": 501,
        "console_user": "tester",
        "session_id": "console-session-1",
        "boot_id": "boot-1",
        "boot_time_ns": 1_700_000_000_000_000_000,
        "on_console": True,
        "login_done": True,
        "unlocked": True,
        "locked": False,
        "loginwindow_active": False,
        "fast_user_switching": False,
        "screensaver": False,
        "console_session_active": True,
    }
    base.update(overrides)
    return base


def _permissions(**overrides: Any) -> dict[str, Any]:
    base = {
        "accessibility_trusted": True,
        "screen_recording": True,
        "listen_access": True,
        "input_monitoring": True,
        "explicit_setup": False,
    }
    base.update(overrides)
    return base


def _input_tap(**overrides: Any) -> dict[str, Any]:
    base = {
        "healthy": True,
        "enabled": True,
        "listen_access": True,
        "session_unlocked": True,
        "injection_separable": True,
    }
    base.update(overrides)
    return base


def _cua(**overrides: Any) -> dict[str, Any]:
    base = {
        "app_path": "/Applications/CuaDriver.app",
        "app_present": True,
        "bundle_id": CUA_APP_BUNDLE_ID,
        "version": "0.55.0",
        "team_id": CUA_TEAM_ID,
        "signing_identifier": CUA_APP_BUNDLE_ID,
        "app_executable_sha256": "a" * 64,
        "app_executable_size": 53103856,
        "cli_path": "/Applications/CuaDriver.app/Contents/MacOS/cua-driver",
        "cli_sha256": "a" * 64,
        "cli_size": 53103856,
        "signature_valid": True,
        "release_identity": True,
        "cli_integrity": True,
    }
    base.update(overrides)
    return base


class ProbeHost:
    """Simulated native bridge for MacOSProbe/MacOSWatchdog contract tests."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.permissions = _permissions()
        self.session = _session()
        self.input_tap = _input_tap()
        self.cua = _cua()
        self.displays = _displays()
        self.volume: dict[str, Any] = {
            "volume_id": "VOL-1",
            "apfs": True,
            "case_sensitive": False,
            "unicode_normalization_insensitive": True,
            "alias_detection": True,
        }
        self.front_payload: dict[str, Any] = self.make_front(
            matches=[self.window_entry()],
            ax_focused=self.ax_focused(),
        )
        self.list_payload: dict[str, Any] = {
            "ok": True,
            "displays": self.displays,
            "windows": [self.window_entry()],
        }
        self.focused_controls: list[dict[str, Any]] = []
        self.approve_response: dict[str, Any] = {
            "ok": True,
            "nonce_sha256": "b" * 64,
            "prompt_id": "prompt-1",
            "approved": True,
            "expired": False,
            "epoch": 1,
        }
        self.notifications: dict[str, list[Callable[[HostMessage], None]]] = {}
        self.disconnect_callbacks: list[Callable[[str], None]] = []
        self.fail_kinds: set[str] = set()
        self.malformed_actions: set[str] = set()
        self.closed = False
        self.alive = True
        self.watch_start_error: str | None = None
        self.arch = "arm64"
        self.counter = 0

    def window_entry(self, **overrides: Any) -> dict[str, Any]:
        return _window_entry(**overrides)

    def ax_focused(self, **overrides: Any) -> dict[str, Any]:
        base = {
            "window_id": 77,
            "pid": 4321,
            "role": "AXWindow",
            "subrole": "AXStandardWindow",
            "title": "Records",
            "bounds": {"x": 100, "y": 120, "width": 400, "height": 300},
            "secure_input": False,
            "modal": False,
        }
        base.update(overrides)
        return base

    def make_front(
        self,
        *,
        matches: list[dict[str, Any]],
        ax_focused: dict[str, Any],
        frontmost: dict[str, Any] | None = None,
        protected_surface: bool = False,
        protected_reason: str | None = None,
        secure_input_focus: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": True,
            "displays": self.displays,
            "frontmost": frontmost
            or {
                "pid": 4321,
                "bundle_id": "com.example.Records",
                "bundle_path": "/Applications/Records.app",
                "app_name": "Records",
                "launch_time_ns": 1_700_000_000_000_000_000,
                "is_host": False,
            },
            "ax_focused": ax_focused,
            "matches": matches,
            "protected_surface": protected_surface,
            "protected_reason": protected_reason,
            "secure_input_focus": secure_input_focus,
        }
        return payload

    def start(self) -> ProbeHost:
        return self

    def call(
        self,
        kind: str,
        body: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> Mapping[str, Any]:
        del timeout_s
        payload = dict(body)
        self.calls.append((kind, payload))
        if kind in self.fail_kinds:
            raise BridgeClosed("simulated native bridge failure")
        if not self.alive:
            raise BridgeClosed("bridge is closed")
        if kind == "front_window":
            action = payload.get("action", "current")
            if action == "list":
                return self.list_payload
            return self.front_payload
        if kind == "approve":
            response = dict(self.approve_response)
            if "nonce_sha256" not in response or response["nonce_sha256"] == "echo":
                response["nonce_sha256"] = hashlib.sha256(
                    str(payload.get("prompt_id", "")).encode()
                ).hexdigest()
            return response
        if kind != "status":
            raise AssertionError(f"unexpected bridge call kind {kind}")
        action = str(payload.get("action", ""))
        if action in self.malformed_actions:
            return {"ok": True}
        if action == "capabilities":
            return {
                "ok": True,
                "platform": "macos",
                "os_version": "14.5",
                "os_major": int(self.session.get("os_major", 14)),
                "os_minor": 5,
                "arch": self.arch,
                "hardware": "Mac14,2",
                "window_server": True,
                "permissions": dict(self.permissions),
                "session": dict(self.session),
                "input_tap": dict(self.input_tap),
                "cua": dict(self.cua),
                "displays": self.displays,
            }
        if action == "session":
            return {"ok": True, "session": dict(self.session)}
        if action == "displays":
            return {"ok": True, "displays": self.displays}
        if action == "focused_control":
            return {"ok": True, "controls": list(self.focused_controls)}
        if action == "workspace":
            return {"ok": True, "volume": dict(self.volume)}
        if action == "watch_start":
            if self.watch_start_error:
                return {"ok": False, "error": self.watch_start_error}
            return {"ok": True, "input_tap": dict(self.input_tap)}
        if action in ("watch_stop", "watch_health"):
            return {"ok": True, "input_tap": dict(self.input_tap)}
        if action == "permissions":
            return {
                "ok": True,
                "permission": payload.get("permission"),
                "granted": True,
                "explanation": "setup",
            }
        return {"ok": False, "error": "unsupported_action"}

    def on_notification(self, kind: str, callback: Callable[[HostMessage], None]) -> None:
        self.notifications.setdefault(kind, []).append(callback)

    def remove_notification(self, kind: str, callback: Callable[[HostMessage], None]) -> None:
        items = self.notifications.get(kind, [])
        self.notifications[kind] = [item for item in items if item is not callback]

    def on_disconnect(self, callback: Callable[[str], None]) -> None:
        self.disconnect_callbacks.append(callback)

    def remove_disconnect(self, callback: Callable[[str], None]) -> None:
        self.disconnect_callbacks = [
            item for item in self.disconnect_callbacks if item is not callback
        ]

    def emit(self, kind: str, body: Mapping[str, Any], *, epoch: int = 0) -> None:
        self.counter += 1
        message = HostMessage(v=1, id=f"h-{self.counter}", kind=kind, epoch=epoch, body=dict(body))
        for callback in list(self.notifications.get(kind, [])):
            callback(message)

    def disconnect(self, reason: str = "host_closed") -> None:
        self.alive = False
        for callback in list(self.disconnect_callbacks):
            callback(reason)

    def close(self) -> None:
        self.closed = True
        self.alive = False

    def status_actions(self) -> list[str]:
        return [str(body.get("action")) for kind, body in self.calls if kind == "status"]


def _probe(host: ProbeHost | None = None, **kwargs: Any) -> tuple[MacOSProbe, ProbeHost]:
    bridge = host or ProbeHost()
    probe = MacOSProbe(bridge=bridge, **kwargs)
    return probe, bridge


@contextlib.contextmanager
def _pipe_host(
    handler: Callable[[str, dict[str, Any]], Mapping[str, Any] | None] | None = None,
    *,
    handshake: str = "ok",
    nonce: bytes = b"N" * 32,
) -> Iterator[tuple[MacHostBridge, PipeHost]]:
    peer = PipeHost(handler=handler, handshake=handshake, nonce=nonce)
    peer.start()
    bridge = MacHostBridge(
        read_fd=peer.worker_read_fd,
        write_fd=peer.worker_write_fd,
        nonce_fd=peer.worker_nonce_fd,
        default_timeout_s=1.0,
    )
    try:
        yield bridge, peer
    finally:
        with contextlib.suppress(Exception):
            bridge.close()
        peer.close()


class PipeHost:
    """Real anonymous-pipe peer implementing the strict NDJSON host side."""

    def __init__(
        self,
        *,
        handler: Callable[[str, dict[str, Any]], Mapping[str, Any] | None] | None = None,
        handshake: str = "ok",
        nonce: bytes = b"N" * 32,
    ) -> None:
        self.worker_read_fd, self.host_write_fd = os.pipe()
        self.host_read_fd, self.worker_write_fd = os.pipe()
        self.worker_nonce_fd, self.nonce_write_fd = os.pipe()
        self.handler = handler
        self.handshake = handshake
        self.nonce = nonce
        self.received: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._response_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._leftover = bytearray()
        self._closed = False
        self.thread = threading.Thread(target=self._run, name="test-pipe-host", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _write_raw(self, data: bytes) -> None:
        with self._lock:
            if self._closed:
                return
            os.write(self.host_write_fd, data)

    def send_line(self, message: Mapping[str, Any]) -> None:
        self._write_raw(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")

    def send_response(
        self,
        message: Mapping[str, Any],
        body: Mapping[str, Any],
        *,
        epoch: int | None = None,
    ) -> None:
        self.send_line(
            {
                "v": 1,
                "id": message["id"],
                "kind": message["kind"],
                "epoch": int(message.get("epoch", 0)) if epoch is None else epoch,
                "body": dict(body),
            }
        )

    def send_notification(
        self, kind: str, body: Mapping[str, Any], *, message_id: str | None = None
    ) -> None:
        self._write_raw(
            json.dumps(
                {
                    "v": 1,
                    "id": message_id or f"hn-{time.monotonic_ns()}",
                    "kind": kind,
                    "epoch": 0,
                    "body": dict(body),
                },
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        )

    def _read_next(self) -> bytes | None:
        pending = bytearray(self._leftover)
        self._leftover = bytearray()
        while True:
            if pending:
                newline = pending.find(b"\n")
                if newline >= 0:
                    line = bytes(pending[:newline])
                    self._leftover = bytearray(pending[newline + 1 :])
                    return line
            try:
                chunk = os.read(self.host_read_fd, 4096)
            except OSError:
                return None
            if not chunk:
                return None
            pending.extend(chunk)

    def _run(self) -> None:
        try:
            if self.handshake == "short_nonce":
                os.write(self.nonce_write_fd, b"short")
                os.close(self.nonce_write_fd)
                return
            os.write(self.nonce_write_fd, self.nonce)
            os.close(self.nonce_write_fd)
            line = self._read_next()
            if line is None:
                return
            hello = json.loads(line.decode("utf-8"))
            self.received.append(hello)
            if self.handshake == "wrong_nonce":
                self.send_line(
                    {
                        "v": 1,
                        "id": "hello",
                        "kind": "hello",
                        "epoch": 0,
                        "body": {
                            "ok": True,
                            "role": "host",
                            "bundle_id": APP_BUNDLE_ID,
                            "nonce_sha256": hashlib.sha256(b"wrong").hexdigest(),
                        },
                    }
                )
                time.sleep(0.2)
                return
            if self.handshake == "malformed_hello":
                self._write_raw(b"{not json}\n")
                time.sleep(0.2)
                return
            nonce_digest = hashlib.sha256(self.nonce).hexdigest()
            if hello.get("body", {}).get("nonce_sha256") != nonce_digest:
                return
            self.send_line(
                {
                    "v": 1,
                    "id": "hello",
                    "kind": "hello",
                    "epoch": 0,
                    "body": {
                        "ok": True,
                        "role": "host",
                        "bundle_id": APP_BUNDLE_ID,
                        "host_pid": os.getpid(),
                        "nonce_sha256": nonce_digest,
                        "protocol": 1,
                    },
                }
            )
            while True:
                line = self._read_next()
                if line is None:
                    return
                try:
                    message = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                self.received.append(message)
                if self.handler is None:
                    continue
                reply = self.handler(str(message.get("kind")), dict(message))
                if reply is not None:
                    self.send_response(message, reply)
        except OSError:
            return

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        for fd in (self.host_write_fd, self.host_read_fd):
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            os.close(self.nonce_write_fd)
        self.thread.join(timeout=1.0)


# ---------------------------------------------------------------------------
# Profile pin, manifest and Cua release verification
# ---------------------------------------------------------------------------


def test_macos_profile_pin_matches_verified_official_arm64_release() -> None:
    profile = load_desktop_profile()
    pin = profile.manifest.macos
    assert pin is not None
    assert pin.arch == "arm64"
    assert pin.min_os_major == 14
    assert pin.app_path == "/Applications/CuaDriver.app"
    assert pin.app_bundle_id == "com.trycua.driver"
    assert pin.app_version == "0.55.0"
    assert pin.app_executable == "cua-driver"
    assert pin.signing_identifier == "com.trycua.driver"
    assert pin.team_id == "YCK386LBJ7"
    assert pin.release_tag == "cua-driver-rs-v0.55.0"
    assert pin.asset == "cua-driver-rs-0.55.0-darwin-arm64.tar.gz"
    assert pin.asset_sha256 == ("2749dfbc95d5735fd848926725bb8dae137a3526c239e1ef2cd7ae0767956878")
    assert pin.asset_size == 70055788
    assert pin.app_executable_sha256 == (
        "cfcbf081f6aece19c723eb9b83b20ef94fcbf477ba5df33a9b35ff9f7fb6e250"
    )
    assert pin.app_executable_size == 53103856
    assert pin.standalone_cli_sha256 == (
        "eebc22cb1251d9546ee6417eaa74dcf77899810c9dfe8f6dac60617bfa0ca451"
    )
    assert pin.standalone_cli_size == 53103536
    assert pin.mcp_argv == ("mcp",)
    assert pin.protocol_version == "2024-11-05"
    assert set(pin.permissions) == {"accessibility", "screen_recording", "input_monitoring"}
    assert "macos-arm64" in profile.manifest.platforms
    data = json.loads(Path(profile.path).read_text(encoding="utf-8"))
    assert data["cua_driver"]["macos"]["team_id"] == "YCK386LBJ7"


def test_macos_profile_rejects_tampered_pin(tmp_path: Path) -> None:
    original = Path(load_desktop_profile().path)
    data = json.loads(original.read_text(encoding="utf-8"))
    mutations: tuple[Callable[[dict[str, Any]], None], ...] = (
        lambda d: d["cua_driver"]["macos"].__setitem__("arch", "x86_64"),
        lambda d: d["cua_driver"]["macos"].__setitem__("app_path", "/tmp/CuaDriver.app"),
        lambda d: d["cua_driver"]["macos"].__setitem__("team_id", "BAD"),
        lambda d: d["cua_driver"]["macos"].__setitem__("app_executable_sha256", "nothex"),
        lambda d: d["cua_driver"]["macos"].__setitem__("min_os_major", 13),
        lambda d: d["cua_driver"]["macos"].__setitem__("mcp_argv", ["mcp", "--x"]),
        lambda d: d["cua_driver"]["macos"]["allowed_tools"].append("click"),
        lambda d: d["cua_driver"]["macos"].__setitem__("tools_digest", "0" * 64),
        lambda d: d["cua_driver"]["macos"]["tool_schemas"]["get_window_state"][
            "input_schema"
        ].__setitem__("required", ["pid"]),
    )
    for mutate in mutations:
        tampered = json.loads(json.dumps(data))
        mutate(tampered)
        path = tmp_path / f"profile-{time.monotonic_ns()}.json"
        path.write_text(json.dumps(tampered), encoding="utf-8")
        with pytest.raises(DesktopConfigurationError):
            load_desktop_profile(path)


def _fake_cua_tree(
    tmp_path: Path, pin: CuaMacOSPin, *, app_bytes: bytes, cli_bytes: bytes
) -> tuple[Path, Path, CuaMacOSPin]:
    app = tmp_path / "CuaDriver.app"
    executable_dir = app / "Contents" / "MacOS"
    executable_dir.mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>com.trycua.driver</string>
<key>CFBundleShortVersionString</key><string>0.55.0</string>
<key>CFBundleExecutable</key><string>cua-driver</string>
</dict></plist>
""",
        encoding="utf-8",
    )
    executable = executable_dir / "cua-driver"
    executable.write_bytes(app_bytes)
    executable.chmod(0o755)
    standalone = tmp_path / "cua-driver"
    standalone.write_bytes(cli_bytes)
    standalone.chmod(0o755)
    test_pin = replace(
        pin,
        app_path=str(app),
        app_executable_sha256=hashlib.sha256(app_bytes).hexdigest(),
        app_executable_size=len(app_bytes),
        standalone_cli_sha256=hashlib.sha256(cli_bytes).hexdigest(),
        standalone_cli_size=len(cli_bytes),
    )
    return app, standalone, test_pin


def _codesign_runner_factory(
    *, valid: bool = True, team: str = "YCK386LBJ7", spctl: int = 0
) -> tuple[Callable[[Any], tuple[int, str, str]], list[list[str]]]:
    commands: list[list[str]] = []

    def runner(command: Any) -> tuple[int, str, str]:
        args = [str(item) for item in command]
        commands.append(args)
        if args[0].endswith("codesign") and "--verify" in args:
            return (0 if valid else 1, "", "" if valid else "invalid signature")
        if args[0].endswith("codesign") and "-dv" in args:
            return (
                0,
                "",
                f"Identifier=com.trycua.driver\nTeamIdentifier={team}\nAuthority=Developer ID Application: Example\n",
            )
        if args[0].endswith("spctl"):
            return (spctl, "", "")
        return (0, "", "")

    return runner, commands


def test_verify_cua_installation_checks_pin_signature_and_team(tmp_path: Path) -> None:
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    app, standalone, test_pin = _fake_cua_tree(
        tmp_path, pin, app_bytes=b"app-binary", cli_bytes=b"cli-binary"
    )
    runner, commands = _codesign_runner_factory()
    installation = verify_cua_installation(
        test_pin,
        app_path=app,
        cli_path=app / "Contents" / "MacOS" / "cua-driver",
        runner=runner,
        platform_name="darwin",
    )
    assert installation.signature_valid is True
    assert installation.release_identity is True
    assert installation.team_id == "YCK386LBJ7"
    assert installation.cli_sha256 == hashlib.sha256(b"app-binary").hexdigest()
    assert any("--verify" in cmd for cmd in commands)
    assert any("--deep" in cmd for cmd in commands)
    # The pinned standalone official CLI is also accepted with an app bundle.
    standalone_installation = verify_cua_installation(
        test_pin,
        app_path=app,
        cli_path=standalone,
        runner=_codesign_runner_factory()[0],
        platform_name="darwin",
    )
    assert standalone_installation.cli_sha256 == hashlib.sha256(b"cli-binary").hexdigest()
    # Wrong CLI bytes, wrong team, invalid signature, Gatekeeper rejection and
    # wrong app path all fail closed.
    bad_cli = tmp_path / "bad-cli"
    bad_cli.write_bytes(b"evil")
    bad_cli.chmod(0o755)
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            test_pin, app_path=app, cli_path=bad_cli, runner=runner, platform_name="darwin"
        )
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            test_pin,
            app_path=app,
            cli_path=app / "Contents" / "MacOS" / "cua-driver",
            runner=_codesign_runner_factory(team="OTHERTEAM1")[0],
            platform_name="darwin",
        )
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            test_pin,
            app_path=app,
            cli_path=app / "Contents" / "MacOS" / "cua-driver",
            runner=_codesign_runner_factory(valid=False)[0],
            platform_name="darwin",
        )
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            test_pin,
            app_path=app,
            cli_path=app / "Contents" / "MacOS" / "cua-driver",
            runner=_codesign_runner_factory(spctl=3)[0],
            platform_name="darwin",
        )
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            test_pin,
            app_path=tmp_path / "Other.app",
            cli_path=standalone,
            runner=runner,
            platform_name="darwin",
        )
    # Non-Darwin host without an injected runner fails closed instead of faking.
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            test_pin,
            app_path=app,
            cli_path=standalone,
            platform_name="linux",
        )


def test_cua_setup_commands_only_run_in_explicit_operator_setup(tmp_path: Path) -> None:
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    app, _standalone, test_pin = _fake_cua_tree(
        tmp_path, pin, app_bytes=b"app-binary", cli_bytes=b"cli-binary"
    )
    commands: list[list[str]] = []

    def runner(command: Any) -> tuple[int, str, str]:
        args = [str(item) for item in command]
        commands.append(args)
        if args[0].endswith("codesign") and "--verify" in args:
            return (0, "", "")
        if args[0].endswith("codesign") and "-dv" in args:
            return (
                0,
                "",
                "Identifier=com.trycua.driver\nTeamIdentifier=YCK386LBJ7\n"
                "Authority=Developer ID Application: Example\n",
            )
        if args[0].endswith("spctl"):
            return (0, "", "")
        if args[-1] == "doctor":
            return (0, "doctor ok", "")
        if args[-2:] == ["permissions", "grant"]:
            return (0, "grant ok", "")
        return (0, "", "")

    with pytest.raises(MacSetupError):
        macos_module.run_cua_setup(
            test_pin,
            app / "Contents" / "MacOS" / "cua-driver",
            "doctor",
            explicit_setup=False,
            runner=runner,
            platform_name="darwin",
        )
    code, output = macos_module.run_cua_setup(
        test_pin,
        app / "Contents" / "MacOS" / "cua-driver",
        "doctor",
        explicit_setup=True,
        runner=runner,
        platform_name="darwin",
    )
    assert code == 0 and output == "doctor ok"
    assert any(cmd[-1] == "doctor" for cmd in commands)
    grant_code, _grant_output = macos_module.run_cua_setup(
        test_pin,
        app / "Contents" / "MacOS" / "cua-driver",
        "permissions_grant",
        explicit_setup=True,
        runner=runner,
        platform_name="darwin",
    )
    assert grant_code == 0
    assert any(cmd[-2:] == ["permissions", "grant"] for cmd in commands)


def test_setup_rejects_bad_permissions_and_unavailable_relaunch_skips_read() -> None:
    probe, host = _probe()
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    with pytest.raises(MacSetupError):
        probe.request_setup_permission_prompt("camera")
    assert host.calls == []
    session = MacSetupSession(probe, pin)
    with pytest.raises(MacSetupError):
        session.request_host_permission("camera")
    host.permissions = _permissions(accessibility_trusted=False)
    reads: list[int] = []

    def window_read() -> Mapping[str, Any]:
        reads.append(1)
        raise AssertionError("window read must not run when capabilities are unavailable")

    caps = session.verify_after_relaunch(window_read=window_read)
    assert caps.available is False and "accessibility_trusted" in caps.missing
    assert reads == []


def test_cua_installation_rejects_symlinks_plist_mismatch_and_setup_failures(
    tmp_path: Path,
) -> None:
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    app, standalone, test_pin = _fake_cua_tree(
        tmp_path, pin, app_bytes=b"app-binary", cli_bytes=b"cli-binary"
    )
    runner, _commands = _codesign_runner_factory()
    linked_cli = tmp_path / "linked-cli"
    linked_cli.symlink_to(standalone)
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            test_pin,
            app_path=app,
            cli_path=linked_cli,
            runner=runner,
            platform_name="darwin",
        )
    linked_app = tmp_path / "LinkedCuaDriver.app"
    linked_app.symlink_to(app, target_is_directory=True)
    linked_pin = replace(test_pin, app_path=str(linked_app))
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            linked_pin,
            app_path=linked_app,
            cli_path=standalone,
            runner=runner,
            platform_name="darwin",
        )

    plist_path = app / "Contents" / "Info.plist"
    original_plist = plist_path.read_bytes()
    try:
        for old, new in (
            (b"0.55.0", b"0.55.1"),
            (b"com.trycua.driver", b"com.evil.driver"),
            (b"cua-driver", b"other-driver"),
        ):
            plist_path.write_bytes(original_plist.replace(old, new))
            with pytest.raises(CuaVerificationError):
                verify_cua_installation(
                    test_pin,
                    app_path=app,
                    cli_path=standalone,
                    runner=runner,
                    platform_name="darwin",
                )
    finally:
        plist_path.write_bytes(original_plist)
    executable = app / "Contents" / "MacOS" / "cua-driver"
    real_executable = tmp_path / "real-cua-driver"
    real_executable.write_bytes(b"app-binary")
    executable.unlink()
    executable.symlink_to(real_executable)
    with pytest.raises(CuaVerificationError):
        verify_cua_installation(
            test_pin,
            app_path=app,
            cli_path=standalone,
            runner=runner,
            platform_name="darwin",
        )

    second = tmp_path / "second"
    second.mkdir()
    app2, standalone2, test_pin2 = _fake_cua_tree(
        second, pin, app_bytes=b"app-binary", cli_bytes=b"cli-binary"
    )
    commands: list[list[str]] = []

    def failing_runner(command: Any) -> tuple[int, str, str]:
        args = [str(item) for item in command]
        commands.append(args)
        if args[0].endswith("codesign") and "--verify" in args:
            return (0, "", "")
        if args[0].endswith("codesign") and "-dv" in args:
            return (
                0,
                "",
                "Identifier=com.trycua.driver\nTeamIdentifier=YCK386LBJ7\n"
                "Authority=Developer ID Application: Example\n",
            )
        if args[0].endswith("spctl"):
            return (0, "", "")
        if args[-1] == "doctor":
            return (1, "", "boom")
        return (0, "", "")

    with pytest.raises(MacSetupError):
        macos_module.run_cua_setup(
            test_pin2,
            standalone2,
            "doctor",
            explicit_setup=True,
            runner=failing_runner,
            platform_name="darwin",
        )
    assert any(cmd[-1] == "doctor" for cmd in commands)
    with pytest.raises(MacSetupError):
        macos_module.run_cua_setup(
            test_pin2,
            standalone2,
            "unknown-step",
            explicit_setup=True,
            runner=failing_runner,
            platform_name="darwin",
        )
    with pytest.raises(MacSetupError):
        macos_module.run_cua_setup(
            test_pin2,
            second / "missing-cli",
            "doctor",
            explicit_setup=True,
            runner=failing_runner,
            platform_name="darwin",
        )
    commands.clear()
    bad_runner, bad_commands = _codesign_runner_factory(team="WRONGTEAM1")
    with pytest.raises(CuaVerificationError):
        macos_module.run_cua_setup(
            test_pin2,
            standalone2,
            "doctor",
            explicit_setup=True,
            runner=bad_runner,
            platform_name="darwin",
        )
    assert any("--verify" in cmd for cmd in bad_commands)
    assert not any(cmd[-1] == "doctor" for cmd in bad_commands)
    assert app2.is_dir()


# ---------------------------------------------------------------------------
# Strict host IPC, nonce handshake and credential descriptor
# ---------------------------------------------------------------------------


def test_bridge_message_validation_is_strict() -> None:
    valid = {"v": 1, "id": "w1", "kind": "status", "epoch": 0, "body": {"action": "displays"}}
    message = decode_bridge_message(valid)
    assert message.kind == "status" and message.body["action"] == "displays"
    encoded = encode_bridge_message("status", "w1", 0, {"action": "displays"})
    assert encoded.endswith(b"\n") and len(encoded) <= 64 * 1024
    bad_cases: list[dict[str, Any]] = [
        {k: v for k, v in valid.items() if k != "body"},
        {**valid, "extra": 1},
        {**valid, "v": 2},
        {**valid, "v": True},
        {**valid, "id": "bad id"},
        {**valid, "kind": "shell"},
        {**valid, "epoch": -1},
        {**valid, "epoch": True},
        {**valid, "body": []},
    ]
    for raw in bad_cases:
        with pytest.raises(BridgeProtocolError):
            decode_bridge_message(raw)
    with pytest.raises(BridgeProtocolError):
        decode_bridge_message({**valid, "epoch": 1}, last_epoch=2)
    assert authored_bridge_spec()["allowed_kinds"] == sorted(
        {
            "hello",
            "task",
            "heartbeat",
            "front_window",
            "event",
            "approve",
            "cancel",
            "stopped",
            "status",
            "shutdown",
        }
    )
    with pytest.raises(BridgeProtocolError):
        encode_bridge_message("status", "x", 0, {"blob": "a" * (64 * 1024)})
    with pytest.raises(BridgeProtocolError):
        encode_bridge_message("shell", "x", 0, {})


def test_pipe_bridge_nonce_handshake_and_request_response() -> None:
    def handler(kind: str, message: dict[str, Any]) -> Mapping[str, Any] | None:
        if kind == "status":
            return {"ok": True, "action": message["body"]["action"]}
        if kind == "front_window":
            return {"ok": True, "matches": []}
        return {"ok": False, "error": "unexpected"}

    with _pipe_host(handler) as (bridge, peer):
        started = bridge.start()
        assert started is bridge
        assert bridge.alive
        status = bridge.call("status", {"action": "displays"})
        assert status == {"ok": True, "action": "displays"}
        front = bridge.call("front_window", {"action": "current"})
        assert front == {"ok": True, "matches": []}
        bridge.notify("event", {"status": "working", "active_operation": "observe"})
        time.sleep(0.05)
        kinds = [message["kind"] for message in peer.received]
        assert kinds[:2] == ["hello", "status"]
        assert "front_window" in kinds
        assert "event" in kinds
        hello = peer.received[0]
        assert hello["kind"] == "hello" and hello["body"]["protocol"] == 1
        assert hello["body"]["nonce_sha256"] == hashlib.sha256(b"N" * 32).hexdigest()
        assert bridge.call("status", {"action": "again"})["action"] == "again"


def test_pipe_bridge_faults_fail_closed() -> None:
    # Short nonce descriptor fails closed.
    with (
        _pipe_host(handshake="short_nonce") as (bridge, _peer),
        pytest.raises((BridgeProtocolError, BridgeTimeout, BridgeClosed)),
    ):
        bridge.start()
    # Wrong nonce proof from the host fails closed.
    with _pipe_host(handshake="wrong_nonce") as (bridge, _peer), pytest.raises(BridgeProtocolError):
        bridge.start()
    # Malformed hello line fails closed.
    with (
        _pipe_host(handshake="malformed_hello") as (bridge, _peer),
        pytest.raises((BridgeProtocolError, BridgeClosed)),
    ):
        bridge.start()

    # Oversized line after handshake fails closed and invokes disconnect callbacks.
    with _pipe_host(lambda kind, msg: {"ok": True}) as (bridge, peer):
        bridge.start()
        disconnected: list[str] = []
        bridge.on_disconnect(disconnected.append)
        peer._write_raw(b"{" + b" " * (64 * 1024) + b"\n")
        deadline = time.monotonic() + 2.0
        while not disconnected and time.monotonic() < deadline:
            time.sleep(0.01)
        assert disconnected == ["protocol_error"] or "protocol_error" in disconnected
        assert not bridge.alive
        with pytest.raises(BridgeClosed):
            bridge.call("status", {"action": "displays"})

    # Duplicate/replayed message ID is rejected.
    with _pipe_host(lambda kind, msg: {"ok": True}) as (bridge, peer):
        bridge.start()
        disconnected = []
        bridge.on_disconnect(disconnected.append)
        peer._write_raw(
            json.dumps(
                {"v": 1, "id": "dup", "kind": "heartbeat", "epoch": 0, "body": {"seq": 1}},
                separators=(",", ":"),
            ).encode()
            + b"\n"
        )
        peer._write_raw(
            json.dumps(
                {"v": 1, "id": "dup", "kind": "heartbeat", "epoch": 0, "body": {"seq": 2}},
                separators=(",", ":"),
            ).encode()
            + b"\n"
        )
        deadline = time.monotonic() + 2.0
        while not disconnected and time.monotonic() < deadline:
            time.sleep(0.01)
        assert disconnected and disconnected[0] == "protocol_error"

    # Request timeout fails closed and marks the bridge dead.
    with _pipe_host(lambda kind, msg: None if kind == "status" else {"ok": True}) as (
        bridge,
        _peer,
    ):
        bridge.start()
        with pytest.raises(BridgeTimeout):
            bridge.call("status", {"action": "slow"}, timeout_s=0.05)
        assert not bridge.alive
        with pytest.raises(BridgeClosed):
            bridge.call("status", {"action": "after"}, timeout_s=0.2)


def test_bridge_constructor_inherited_env_and_unstarted_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError):
        MacHostBridge(read_fd=1, write_fd=1)
    with pytest.raises(ValueError):
        MacHostBridge(read_fd=-1, write_fd=2)
    with pytest.raises(ValueError):
        MacHostBridge(read_fd=True, write_fd=2)
    with pytest.raises(ValueError):
        MacHostBridge(read_fd=0, write_fd=1, nonce_fd=0)
    with pytest.raises(ValueError):
        MacHostBridge(read_fd=0, write_fd=1, credential_fd=1)
    with pytest.raises(ValueError):
        MacHostBridge(read_fd=0, write_fd=1, priority_fd=0)

    # Missing/oversized test nonce overrides fail before reading descriptors.
    missing_nonce = MacHostBridge(read_fd=0, write_fd=1)
    with pytest.raises(BridgeClosed):
        missing_nonce.start()
    bad_override = MacHostBridge(read_fd=0, write_fd=1, read_nonce=False, nonce_override=b"short")
    with pytest.raises(BridgeClosed):
        bad_override.start()

    # Malformed inherited descriptor environment fails closed.
    monkeypatch.setenv("DESKAGENT_HOST_IN_FD", "not-a-descriptor")
    with pytest.raises(BridgeClosed):
        MacHostBridge.from_inherited()
    monkeypatch.setenv("DESKAGENT_HOST_IN_FD", "-2")
    with pytest.raises(BridgeClosed):
        MacHostBridge.from_inherited()
    monkeypatch.setenv("DESKAGENT_HOST_IN_FD", "0")
    monkeypatch.setenv("DESKAGENT_HOST_OUT_FD", "1")
    monkeypatch.setenv("DESKAGENT_NONCE_FD", "")
    with pytest.raises(BridgeClosed):
        MacHostBridge.from_inherited()

    # A bridge that has not completed handshake accepts only a start call.
    with _pipe_host() as (bridge, _peer):
        with pytest.raises(BridgeClosed):
            bridge.call("status", {"action": "displays"})
        with pytest.raises(BridgeClosed):
            bridge.notify("event", {"status": "idle"})
        with pytest.raises(ValueError):
            bridge.on_notification("not-a-kind", lambda _message: None)
        bridge.close()
        assert not bridge.alive
        with pytest.raises(BridgeClosed):
            bridge.start()
        with pytest.raises(BridgeClosed):
            bridge.call("status", {"action": "displays"})
        bridge.close()


def test_pipe_bridge_restrictions_host_acks_and_protocol_faults() -> None:
    with _pipe_host(None) as (bridge, peer):
        bridge.start()
        assert bridge.start() is bridge
        for forbidden in ("hello", "heartbeat", "event", "stopped"):
            with pytest.raises(BridgeProtocolError):
                bridge.call(forbidden, {})
        with pytest.raises(BridgeProtocolError):
            bridge.notify("status", {})
        with pytest.raises(ValueError):
            bridge.on_notification("unknown-kind", lambda _message: None)
        for bad_timeout in (0.0, -1.0, float("nan"), float("inf")):
            with pytest.raises(BridgeTimeout):
                bridge.call("status", {"action": "displays"}, timeout_s=bad_timeout)
        assert bridge.alive

        received: list[tuple[str, str, Mapping[str, Any]]] = []

        def record(message: HostMessage) -> None:
            received.append((message.kind, message.id, dict(message.body)))

        def exploding(_message: HostMessage) -> None:
            raise RuntimeError("callback fault must be contained")

        for kind in ("task", "cancel", "shutdown", "event", "heartbeat", "stopped"):
            bridge.on_notification(kind, exploding)
            bridge.on_notification(kind, record)
        messages = (
            ("task", "host-task-1", {"task_id": "task-1"}),
            ("cancel", "host-cancel-1", {"reason": "operator"}),
            ("shutdown", "host-shutdown-1", {"reason": "quit"}),
            ("event", "host-event-1", {"type": "display_change"}),
            ("heartbeat", "host-heartbeat-1", {"seq": 1}),
            ("stopped", "host-stopped-1", {"reason": "escape"}),
        )
        for kind, message_id, body in messages:
            peer.send_notification(kind, body, message_id=message_id)
        assert _wait_for(lambda: len(received) == len(messages))
        assert [item[0] for item in received] == [kind for kind, _id, _body in messages]
        assert [item[1] for item in received] == [message_id for _k, message_id, _b in messages]
        assert received[0][2] == {"task_id": "task-1"}

        assert _wait_for(
            lambda: (
                {"host-task-1", "host-cancel-1", "host-shutdown-1"}
                <= {
                    str(message["id"])
                    for message in list(peer.received)
                    if message.get("body", {}).get("ok") is True
                    and message.get("body", {}).get("received") is True
                }
            )
        )

    # A mismatched response kind disconnects the bridge and fails the caller closed.
    with _pipe_host(None) as (bridge, peer):
        bridge.start()
        disconnected: list[str] = []
        bridge.on_disconnect(disconnected.append)
        outcomes: list[BaseException] = []

        def request_status() -> None:
            try:
                bridge.call("status", {"action": "displays"}, timeout_s=2.0)
            except Exception as exc:
                outcomes.append(exc)

        thread = threading.Thread(target=request_status, daemon=True)
        thread.start()
        assert _wait_for(lambda: any(item.get("kind") == "status" for item in list(peer.received)))
        request = next(item for item in list(peer.received) if item.get("kind") == "status")
        peer.send_line(
            {
                "v": 1,
                "id": request["id"],
                "kind": "front_window",
                "epoch": 0,
                "body": {"ok": True},
            }
        )
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert len(outcomes) == 1 and isinstance(outcomes[0], (BridgeClosed, BridgeTimeout))
        assert _wait_for(lambda: bool(disconnected))
        assert disconnected[0] == "protocol_error"
        assert not bridge.alive

    # Raw framing/validation faults each disconnect with a protocol error.
    raw_cases: list[list[bytes]] = [
        [b"\xff\xfe\n"],
        [encode_bridge_message("heartbeat", "h-cr", 0, {}).replace(b"\n", b"\r\n")],
        [encode_bridge_message("status", "h-unsolicited", 0, {"ok": True})],
        [
            json.dumps(
                {"v": 1, "id": "h-unknown", "kind": "shell", "epoch": 0, "body": {}},
                separators=(",", ":"),
            ).encode("utf-8")
            + b"\n"
        ],
        [
            encode_bridge_message("heartbeat", "h-epoch-1", 5, {"seq": 1}),
            encode_bridge_message("heartbeat", "h-epoch-2", 2, {"seq": 2}),
        ],
    ]
    for lines in raw_cases:
        with _pipe_host(None) as (bridge, peer):
            bridge.start()
            disconnected = []
            bridge.on_disconnect(disconnected.append)
            for line in lines:
                peer._write_raw(line)
            deadline = time.monotonic() + 2.0
            while not disconnected and time.monotonic() < deadline:
                time.sleep(0.005)
            assert disconnected, lines
            assert disconnected[0] == "protocol_error"
            assert not bridge.alive
            with pytest.raises(BridgeClosed):
                bridge.call("status", {"action": "displays"})


def test_credential_descriptor_is_private_and_validated() -> None:
    read_fd, write_fd = os.pipe()
    os.write(write_fd, json.dumps({"key_id": "anthropic-api", "value": "sk-test-secret"}).encode())
    os.close(write_fd)
    broker = read_credential_descriptor(read_fd, timeout_s=1.0)
    assert broker.key_id == "anthropic-api"
    seen: list[str] = []

    def use_secret(secret: str) -> int:
        seen.append(secret)
        return len(secret)

    assert broker.use(use_secret) == len("sk-test-secret")
    assert seen == ["sk-test-secret"]
    assert "sk-test-secret" not in repr(broker)
    # Empty, malformed, oversized and invalid-field descriptors fail closed.
    for payload in (b"", b"{bad", b"[]", b'{"key_id": 1, "value": "x"}', b"x" * 9000):
        rfd, wfd = os.pipe()
        if payload:
            os.write(wfd, payload)
        os.close(wfd)
        with pytest.raises(macos_module.CredentialDescriptorError):
            read_credential_descriptor(rfd, timeout_s=0.5)


def test_application_support_root_requires_owner_only_0700(tmp_path: Path) -> None:
    root = tmp_path / "DeskAgent"
    created = verify_application_support_root(root)
    assert created == root
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert verify_application_support_root(root) == root
    os.chmod(root, 0o755)
    with pytest.raises(macos_module.CredentialDescriptorError):
        verify_application_support_root(root)
    os.chmod(root, 0o700)
    link = tmp_path / "link"
    link.symlink_to(root)
    with pytest.raises(macos_module.CredentialDescriptorError):
        verify_application_support_root(link)


# ---------------------------------------------------------------------------
# Probe capabilities, permissions, displays and window guards
# ---------------------------------------------------------------------------


def test_capabilities_permission_gating_and_lane_independence() -> None:
    probe, host = _probe()
    caps = probe.capabilities()
    assert caps.available and caps.platform == "macos" and caps.backend == "native"
    assert all(caps.checks.values())
    # Normal capability reads never request a permission prompt.
    assert all("prompt" not in body for _kind, body in host.calls)

    host.permissions.update({"accessibility_trusted": False, "screen_recording": False})
    blocked = probe.capabilities()
    assert not blocked.available
    assert "accessibility_trusted" in blocked.missing
    assert "screen_recording" in blocked.missing
    assert "browser and workspace/tool lanes remain available" in (blocked.detail or "")
    lanes = probe.lane_availability()
    assert lanes["desktop"]["status"] == "blocked"
    assert lanes["browser"]["status"] == "available"
    assert lanes["tools"]["status"] == "available"

    host.permissions.update({"accessibility_trusted": True, "screen_recording": True})
    assert probe.reprobe().available is True

    # Listen access, input tap health and lock state are live required checks.
    for field, value, missing_key in (
        ("listen_access", False, "listen_access"),
        ("healthy", False, "input_tap"),
    ):
        host.permissions = _permissions()
        host.input_tap = _input_tap()
        if field in ("healthy",):
            host.input_tap[field] = value
        else:
            host.permissions[field] = value
        caps = probe.capabilities()
        assert not caps.available and missing_key in caps.missing
    host.permissions = _permissions()
    host.input_tap = _input_tap()
    host.session = _session(unlocked=False, locked=True)
    caps = probe.capabilities()
    assert not caps.available and "session_unlocked" in caps.missing
    assert probe.locked() is True
    host.session = _session()
    assert probe.locked() is False

    # Intel and macOS 13 are out of scope; malformed reports fail closed.
    host.malformed_actions.add("capabilities")
    malformed = probe.capabilities()
    assert not malformed.available
    host.malformed_actions.clear()
    host.arch = "x86_64"
    caps = probe.capabilities()
    assert not caps.available and "arch_arm64" in caps.missing
    host.arch = "arm64"
    host.session = _session(os_major=13)
    caps = probe.capabilities()
    assert not caps.available and "os_version" in caps.missing
    host.session = _session()
    host.cua["signature_valid"] = False
    caps = probe.capabilities()
    assert not caps.available and "cua_signature" in caps.missing
    host.cua = _cua()
    assert probe.capabilities().available


def test_capability_report_requires_cua_identity_and_app_path() -> None:
    probe, host = _probe()
    host.cua["app_path"] = "/tmp/CuaDriver.app"
    assert not probe.capabilities().available
    host.cua = _cua()
    host.cua["bundle_id"] = "com.evil.driver"
    assert not probe.capabilities().available
    host.cua = _cua()
    host.cua["team_id"] = "OTHERTEAM1"
    assert not probe.capabilities().available
    host.cua = _cua()
    host.cua["cli_integrity"] = False
    caps = probe.capabilities()
    assert not caps.available and "cua_cli_integrity" in caps.missing
    host.cua = _cua()
    host.input_tap["injection_separable"] = False
    caps = probe.capabilities()
    assert caps.available  # semantic desktop remains available
    assert probe.point_input_allowed() is False
    host.input_tap["injection_separable"] = True
    probe.mark_fixture_anchor_verified(True)
    assert probe.point_input_allowed() is True


def test_probe_bridge_faults_and_malformed_host_reports() -> None:
    probe, host = _probe()
    host.fail_kinds.add("status")
    caps = probe.capabilities()
    assert not caps.available
    assert caps.platform == "macos" and caps.backend == "native"
    assert caps.checks == {"bridge": False}
    assert caps.missing == ("bridge",)
    assert "simulated native bridge failure" in (caps.reason or "")
    with pytest.raises(PlatformUnavailable):
        probe.display_layout()
    with pytest.raises(PlatformUnavailable):
        probe.session_state()
    with pytest.raises(PlatformUnavailable):
        probe.workspace_contract("/tmp")
    with pytest.raises(PlatformUnavailable):
        probe.focused_control_evidence(4321)
    with pytest.raises(PlatformUnavailable):
        probe.watch_input(StopController())
    with pytest.raises(TypeError):
        probe.watch_input(object())
    assert probe.locked() is True
    host.fail_kinds.clear()
    assert probe.capabilities().available

    # Front-window bridge faults fail closed for reads and dispatch verification.
    front_probe, front_host = _probe()
    front = front_probe.front_window()
    assert front is not None
    layout = front_probe.display_layout()
    session_fp = front_probe.session_fingerprint()
    front_host.fail_kinds.add("front_window")
    with pytest.raises(PlatformUnavailable):
        front_probe.front_window()
    with pytest.raises(PlatformUnavailable):
        front_probe.list_windows()
    with pytest.raises(PlatformUnavailable):
        front_probe.verify_dispatch_target(
            front, expected_layout=layout, session_fingerprint=session_fp
        )

    # Malformed report shapes never fabricate a capability pass.
    malformed_probe, malformed_host = _probe()
    malformed_host.malformed_actions.add("capabilities")
    malformed = malformed_probe.capabilities()
    assert not malformed.available
    assert malformed.reason == "native host capability report is malformed"
    assert malformed.checks == {"bridge": True}
    malformed_host.malformed_actions.clear()
    malformed_host.permissions["accessibility_trusted"] = "yes"
    bad_bool = malformed_probe.capabilities()
    assert not bad_bool.available
    assert bad_bool.reason == "native host capability report is malformed"
    malformed_host.permissions = _permissions()
    duplicated = dict(_displays()[0])
    malformed_host.displays = [dict(duplicated), {**duplicated, "name": "Duplicate"}]
    bad_display = malformed_probe.capabilities()
    assert not bad_display.available and "display_layout" in bad_display.missing
    with pytest.raises(PlatformUnavailable):
        malformed_probe.display_layout()
    malformed_host.displays = _displays()
    for action in ("session", "displays", "focused_control", "workspace"):
        malformed_host.malformed_actions.add(action)
        if action == "session":
            with pytest.raises(PlatformUnavailable):
                malformed_probe.session_state()
            assert malformed_probe.locked() is True
        elif action == "displays":
            with pytest.raises(PlatformUnavailable):
                malformed_probe.display_layout()
        elif action == "focused_control":
            with pytest.raises(PlatformUnavailable):
                malformed_probe.focused_control_evidence(4321)
        else:
            with pytest.raises(PlatformUnavailable):
                malformed_probe.workspace_contract("/tmp")
        malformed_host.malformed_actions.clear()
    with pytest.raises(ValueError):
        malformed_probe.focused_control_evidence(0)
    with pytest.raises(MacSetupError):
        malformed_probe.request_setup_permission_prompt("camera")


def test_display_layout_quartz_origins_retina_and_fingerprints() -> None:
    probe, host = _probe()
    layout = probe.display_layout()
    assert layout.units == "macos_points"
    assert layout.scale == 2.0
    assert layout.origin_x == 0 and layout.origin_y == 0
    assert layout.mixed_scale is False
    baseline = layout.fingerprint
    host.displays = _displays(
        extra=[
            {
                "id": 2,
                "name": "External Left",
                "x": -1920,
                "y": -200,
                "width": 1920,
                "height": 1080,
                "scale": 1.0,
                "primary": False,
                "rotation": 0,
            }
        ]
    )
    external = probe.display_layout()
    assert external.monitor_at(-100, 0) is not None
    assert external.origin_x == -1920 and external.origin_y == -200
    assert external.width == 1440 - (-1920)
    assert external.height == 900 - (-200)
    assert external.mixed_scale is True
    assert external.fingerprint != baseline
    assert external.unique_monitor_for_bounds(Rect(100, 120, 400, 300)) is not None
    assert external.unique_monitor_for_bounds(Rect(-500, 0, 400, 300)) is not None
    # A spanning window or window outside display fails closed for point actions.
    assert external.unique_monitor_for_bounds(Rect(-50, 0, 400, 300)) is None
    assert external.monitor_at(5000, 5000) is None
    # Rotation/malformed layout fails closed.
    host.displays = _displays(
        extra=[
            {
                "id": 2,
                "name": "Rotated",
                "x": 1440,
                "y": 0,
                "width": 900,
                "height": 1440,
                "scale": 2.0,
                "primary": False,
                "rotation": 90,
            }
        ]
    )
    with pytest.raises(PlatformBlockedError):
        probe.display_layout()
    host.displays = _displays()
    host.displays[0]["width"] = 0
    with pytest.raises(PlatformUnavailable):
        probe.display_layout()


def test_display_layout_parser_and_coordinate_edge_cases() -> None:
    base = _displays()
    invalid_layouts: list[list[dict[str, Any]]] = [
        [],
        [dict(base[0]), {**base[0], "name": "Duplicate"}],
        [{**base[0], "primary": False}],
        [
            dict(base[0]),
            {
                "id": 2,
                "name": "Second Primary",
                "x": 1440,
                "y": 0,
                "width": 1280,
                "height": 800,
                "scale": 2.0,
                "primary": True,
                "rotation": 0,
            },
        ],
        [{**base[0], "scale": 0.0}],
        [{**base[0], "scale": 9.0}],
        [{**base[0], "rotation": 45}],
    ]
    for displays in invalid_layouts:
        probe, host = _probe()
        host.displays = displays
        with pytest.raises(PlatformUnavailable):
            probe.display_layout()

    probe, host = _probe()
    baseline = probe.display_layout().fingerprint
    host.displays = [{**base[0], "rotation": 360}]
    rotated_full = probe.display_layout()
    assert rotated_full.rotated is False
    assert rotated_full.fingerprint == baseline
    host.displays = [{**base[0], "rotation": 180}]
    with pytest.raises(PlatformBlockedError):
        probe.display_layout()

    for point, height in (
        ((float("nan"), 0.0), 900.0),
        ((0.0, float("inf")), 900.0),
        ((0.0, 0.0), 0.0),
        ((0.0, 0.0), -10.0),
    ):
        with pytest.raises(ValueError):
            appkit_to_quartz(point, primary_height=height)
        with pytest.raises(ValueError):
            quartz_to_appkit(point, primary_height=height)
    assert appkit_to_quartz((-100.0, -50.0), primary_height=1080.0) == (-100.0, 1130.0)
    assert quartz_to_appkit((-100.0, 1130.0), primary_height=1080.0) == (-100.0, -50.0)

    bounds = Rect(100, 120, 400, 300)
    assert macos_module.window_local_to_quartz(bounds, (0, 0)) == (100, 120)
    assert macos_module.window_local_to_quartz(bounds, (399, 299)) == (499, 419)
    assert macos_module.window_local_to_quartz(bounds, (0, 0), content_origin=(0, 28)) == (
        100,
        148,
    )
    assert macos_module.window_local_to_quartz(bounds, (399, 271), content_origin=(0, 28)) == (
        499,
        419,
    )
    assert macos_module.quartz_to_window_local(bounds, (110, 168), content_origin=(0, 28)) == (
        10,
        20,
    )
    for bad_local in ((-1, 0), (400, 0), (0, 300)):
        with pytest.raises(FrameBoundsError):
            macos_module.window_local_to_quartz(bounds, bad_local)
    with pytest.raises(FrameBoundsError):
        macos_module.window_local_to_quartz(bounds, (0, 272), content_origin=(0, 28))
    for bad_global in ((99, 120), (500, 419), (499, 420)):
        with pytest.raises(FrameBoundsError):
            macos_module.quartz_to_window_local(bounds, bad_global)

    for bad_pixel in ((-1, 0), (800, 0), (0, 600)):
        with pytest.raises(FrameBoundsError):
            macos_module.retina_pixel_to_window_point(
                bad_pixel, screenshot_size=(800, 600), driver_size=(400, 300)
            )
    for screenshot_size, driver_size in (
        ((0, 600), (400, 300)),
        ((800, 600), (0, 300)),
        ((800, 600), (400, -1)),
    ):
        with pytest.raises(FrameBoundsError):
            macos_module.retina_pixel_to_window_point(
                (0, 0), screenshot_size=screenshot_size, driver_size=driver_size
            )
    assert macos_module.retina_pixel_to_window_point(
        (0, 0), screenshot_size=(1500, 1000), driver_size=(1000, 667)
    ) == (0, 0)
    assert macos_module.retina_pixel_to_window_point(
        (1499, 999), screenshot_size=(1500, 1000), driver_size=(1000, 667)
    ) == (999, 666)


def test_snapshot_geometry_legacy_and_rejection_edge_cases() -> None:
    probe, _host = _probe()
    window = _window_info_for_geometry()
    layout = _retina_layout()
    image = RawImage(width=800, height=600, pixels=b"\x00" * (800 * 600 * 3), channels=3)
    structured = {
        "window_bounds": {"x": 100, "y": 120, "width": 400, "height": 300},
        "coordinate_frame": "window",
        "screenshot_frame_valid": True,
        "frame_scale": 2.0,
        "screenshot_width": 800,
        "screenshot_height": 600,
    }
    geometry = probe.snapshot_geometry(
        structured=structured,
        window=window,
        layout=layout,
        raw_image=image,
        include_screenshot=True,
    )
    assert geometry["screenshot_width"] == 800 and geometry["driver_width"] == 400
    assert geometry["frame_scale"] == 2.0

    missing = object()
    mutation_cases: tuple[tuple[str, Any, type[Exception]], ...] = (
        ("window_bounds", missing, PlatformUnavailable),
        (
            "window_bounds",
            {"x": "100", "y": 120, "width": 400, "height": 300},
            PlatformUnavailable,
        ),
        (
            "window_bounds",
            {"x": 101, "y": 120, "width": 400, "height": 300},
            PlatformMismatchError,
        ),
        ("coordinate_frame", "screen", PlatformBlockedError),
        ("screenshot_frame_valid", False, PlatformBlockedError),
        ("frame_scale", 1.5, PlatformBlockedError),
        ("frame_scale", float("nan"), PlatformUnavailable),
        ("screenshot_width", missing, PlatformUnavailable),
    )
    for key, value, expected in mutation_cases:
        mutated = dict(structured)
        if value is missing:
            mutated.pop(key, None)
        else:
            mutated[key] = value
        with pytest.raises(expected):
            validate_snapshot_geometry(
                structured=mutated, window=window, layout=layout, raw_image=image
            )

    legacy = {key: value for key, value in structured.items() if key != "frame_scale"}
    legacy["screenshot_width"] = 400
    legacy["screenshot_height"] = 300
    legacy_image = RawImage(width=400, height=300, pixels=b"\x00" * (400 * 300 * 3), channels=3)
    legacy_geometry = validate_snapshot_geometry(
        structured=legacy, window=window, layout=layout, raw_image=legacy_image
    )
    assert legacy_geometry.frame_scale == 1.0
    assert legacy_geometry.screenshot_width == 400

    readback_without_pixels = {
        key: value
        for key, value in legacy.items()
        if key not in ("screenshot_width", "screenshot_height")
    }
    no_image = validate_snapshot_geometry(
        structured=readback_without_pixels,
        window=window,
        layout=layout,
        raw_image=None,
        include_screenshot=False,
    )
    assert no_image.screenshot_width == 400 and no_image.frame_scale == 1.0

    transform = FrameTransform(
        window_width=800,
        window_height=600,
        driver_width=400,
        driver_height=300,
        encoded_width=800,
        encoded_height=600,
        scale=2.0,
        driver_units="window_pixels",
    )
    assert probe.point_image_region(transform, Rect(10, 20, 30, 40)) == Rect(20, 40, 60, 80)
    for bad_region in (Rect(-1, 0, 1, 1), Rect(0, 0, 401, 1), Rect(0, 0, 0, 1)):
        with pytest.raises(FrameBoundsError):
            probe.point_image_region(transform, bad_region)
    with pytest.raises(FrameBoundsError):
        probe.point_image_region(replace(transform, driver_width=300), Rect(1, 1, 3, 3))


def test_front_window_unique_match_protected_and_identity_guards() -> None:
    probe, host = _probe()
    front = probe.front_window()
    assert front is not None
    assert front.pid == 4321 and front.window_id == 77
    assert front.bundle_id == "com.example.Records"
    assert front.cua_window_id == 77 and front.cua_pid == 4321
    assert front.launch_time_ns == 1_700_000_000_000_000_000
    assert front.ax_role == "AXWindow"
    assert front.scale == 2.0
    layout = probe.display_layout()
    session_fp = probe.session_fingerprint()
    verified = probe.verify_dispatch_target(
        front, expected_layout=layout, session_fingerprint=session_fp
    )
    assert verified.same_identity(front)
    # Target disappears: no verified foreground window.
    host.front_payload = host.make_front(matches=[], ax_focused=host.ax_focused())
    assert probe.front_window() is None
    # Duplicate/ambiguous match is rejected.
    duplicate = host.window_entry()
    host.front_payload = host.make_front(
        matches=[duplicate, duplicate], ax_focused=host.ax_focused()
    )
    with pytest.raises(PlatformMismatchError):
        probe.front_window()
    # Protected system prompts, Keychain, host itself and secure text are excluded.
    for bundle, path, reason in (
        (
            "com.apple.SecurityAgent",
            "/System/Library/CoreServices/SecurityAgent.app/Contents/Info.plist",
            "protected",
        ),
        (
            "com.apple.keychainaccess",
            "/System/Applications/Utilities/Keychain Access.app/Contents/Info.plist",
            "keychain",
        ),
        (
            "com.apple.loginwindow",
            "/System/Library/CoreServices/loginwindow.app/Contents/Info.plist",
            "loginwindow",
        ),
    ):
        host.front_payload = host.make_front(
            matches=[],
            ax_focused=host.ax_focused(),
            protected_surface=True,
            protected_reason=reason,
        )
        assert probe.front_window() is None
        entry = host.window_entry(bundle_id=bundle, bundle_path=path)
        host.front_payload = host.make_front(matches=[entry], ax_focused=host.ax_focused())
        assert probe.front_window() is None
        assert entry["bundle_id"] == bundle
    host.front_payload = host.make_front(
        matches=[], ax_focused=host.ax_focused(), secure_input_focus=True
    )
    assert probe.front_window() is None
    host.front_payload = host.make_front(
        matches=[host.window_entry(secure=True)], ax_focused=host.ax_focused()
    )
    assert probe.front_window() is None
    host.front_payload = host.make_front(
        matches=[host.window_entry(bundle_id=APP_BUNDLE_ID)],
        ax_focused=host.ax_focused(),
        frontmost={
            "pid": 4321,
            "bundle_id": APP_BUNDLE_ID,
            "bundle_path": "/Applications/DeskAgent.app",
            "app_name": "DeskAgent",
            "launch_time_ns": 1_700_000_000_000_000_000,
            "is_host": True,
        },
    )
    assert probe.front_window() is None

    # Identity/frame/display/session/foreground/modal changes fail closed.
    host.front_payload = host.make_front(
        matches=[host.window_entry()], ax_focused=host.ax_focused()
    )
    assert probe.verify_dispatch_target(
        front, expected_layout=layout, session_fingerprint=session_fp
    )
    changed = host.window_entry(x=140)
    host.front_payload = host.make_front(
        matches=[changed],
        ax_focused=host.ax_focused(bounds={"x": 140, "y": 120, "width": 400, "height": 300}),
    )
    with pytest.raises(PlatformMismatchError):
        probe.verify_dispatch_target(front, expected_layout=layout, session_fingerprint=session_fp)
    # Modal sheet on the same PID from list_windows blocks dispatch.
    host.front_payload = host.make_front(
        matches=[host.window_entry()], ax_focused=host.ax_focused()
    )
    host.list_payload = {
        "ok": True,
        "displays": host.displays,
        "windows": [
            host.window_entry(),
            host.window_entry(window_id=88, modal=True, subrole="AXDialog"),
        ],
    }
    with pytest.raises(PlatformBlockedError):
        probe.verify_dispatch_target(front, expected_layout=layout, session_fingerprint=session_fp)
    host.list_payload["windows"] = [host.window_entry()]
    # Session identity and display configuration changes fail.
    host.session = _session(session_id="console-session-2")
    with pytest.raises(PlatformMismatchError):
        probe.verify_dispatch_target(front, expected_layout=layout, session_fingerprint=session_fp)
    host.session = _session()
    host.displays = _displays(
        extra=[
            {
                "id": 3,
                "name": "Other",
                "x": 1440,
                "y": 0,
                "width": 1280,
                "height": 800,
                "scale": 2.0,
                "primary": False,
                "rotation": 0,
            }
        ]
    )
    with pytest.raises((PlatformMismatchError, PlatformBlockedError)):
        probe.verify_dispatch_target(front, expected_layout=layout, session_fingerprint=session_fp)
    host.displays = _displays()
    host.session = _session(unlocked=False, locked=True)
    with pytest.raises(PlatformBlockedError):
        probe.verify_dispatch_target(front, expected_layout=layout, session_fingerprint=session_fp)


def test_front_window_ax_metadata_mismatches_and_list_filtering() -> None:
    probe, host = _probe()
    host.front_payload = host.make_front(
        matches=[host.window_entry()], ax_focused=host.ax_focused(role="AXButton")
    )
    assert probe.front_window() is None
    host.front_payload = host.make_front(
        matches=[host.window_entry()],
        ax_focused=host.ax_focused(),
        frontmost={
            "pid": 4321,
            "bundle_id": "com.example.Other",
            "bundle_path": "/Applications/Other.app",
            "app_name": "Other",
            "launch_time_ns": 1_700_000_000_000_000_000,
            "is_host": False,
        },
    )
    assert probe.front_window() is None
    host.front_payload = host.make_front(
        matches=[host.window_entry()],
        ax_focused=host.ax_focused(),
        frontmost={
            "pid": 4321,
            "bundle_id": "com.example.Records",
            "bundle_path": "/Applications/Records.app",
            "app_name": "Records",
            "launch_time_ns": 1_700_000_000_000_000_001,
            "is_host": False,
        },
    )
    assert probe.front_window() is None
    tick_mismatch = host.window_entry()
    tick_mismatch["pid_start_ticks"] = 1
    cua_pid_mismatch = host.window_entry()
    cua_pid_mismatch["cua_pid"] = 9999
    wrong_role = host.window_entry()
    wrong_role["ax_role"] = "AXDialog"
    for bad_entry in (
        tick_mismatch,
        cua_pid_mismatch,
        wrong_role,
        host.window_entry(x=1400, width=400),
    ):
        host.front_payload = host.make_front(matches=[bad_entry], ax_focused=host.ax_focused())
        with pytest.raises(PlatformUnavailable):
            probe.front_window()

    host.front_payload = host.make_front(
        matches=[host.window_entry()], ax_focused=host.ax_focused()
    )
    protected = [
        host.window_entry(window_id=88, bundle_id="com.apple.SecurityAgent"),
        host.window_entry(window_id=89, bundle_id=APP_BUNDLE_ID),
        host.window_entry(window_id=90, secure=True),
        host.window_entry(window_id=91, bundle_id="com.apple.loginwindow"),
    ]
    visible = host.window_entry()
    visible["z_index"] = 3
    host.list_payload = {
        "ok": True,
        "displays": host.displays,
        "windows": [visible, *protected],
    }
    listed = probe.list_windows()
    assert len(listed) == 1
    assert listed[0].window_id == 77 and listed[0].z_index == 3
    assert listed[0].scale == 2.0 and listed[0].launch_time_ns == 1_700_000_000_000_000_000
    host.list_payload = {"ok": True, "displays": host.displays, "windows": "bad"}
    with pytest.raises(PlatformUnavailable):
        probe.list_windows()


def test_focused_control_evidence_from_native_host() -> None:
    probe, host = _probe()
    host.focused_controls = [
        {
            "role": "text",
            "ax_role": "AXTextField",
            "name": "Search",
            "bounds": {"x": 120, "y": 450, "width": 200, "height": 28},
            "focused": True,
            "editable": True,
            "enabled": True,
            "showing": True,
        }
    ]
    evidence = probe.focused_control_evidence(4321, Rect(100, 120, 600, 500))
    assert len(evidence) == 1 and evidence[0].focused and evidence[0].editable
    assert evidence[0].role == "text"
    assert host.calls[-1][1]["action"] == "focused_control"


def test_setup_permissions_and_after_relaunch_verification() -> None:
    probe, host = _probe()
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    session = MacSetupSession(probe, pin)
    explanations = session.explanations()
    assert len(explanations) == 3
    assert any("Accessibility" in line for line in explanations)
    assert any("CuaDriver" in line for line in explanations)
    assert any("Input Monitoring" in line for line in explanations)
    session.request_host_permission("input_monitoring")
    assert host.calls[-1] == (
        "status",
        {"action": "permissions", "prompt": True, "permission": "input_monitoring"},
    )
    with pytest.raises(MacSetupError):
        session.request_host_permission("screen_capture")
    # A normal capability call never prompts.
    before = len(host.calls)
    probe.capabilities()
    assert len(host.calls) == before + 1
    assert host.calls[-1][1] == {"action": "capabilities"}
    # After relaunch a real window read must succeed as well as permissions.
    caps = session.verify_after_relaunch(window_read=lambda: {"ok": True})
    assert caps.available
    with pytest.raises(MacSetupError):
        session.verify_after_relaunch(window_read=lambda: {"ok": False})
    with pytest.raises(MacSetupError):
        session.verify_after_relaunch(
            window_read=lambda: (_ for _ in ()).throw(RuntimeError("no window"))
        )


# ---------------------------------------------------------------------------
# Retina / Quartz / AppKit coordinates and shared CuaDriver integration
# ---------------------------------------------------------------------------


def test_coordinate_spaces_retina_appkit_and_title_bar_offsets() -> None:
    assert appkit_to_quartz((100.0, 800.0), primary_height=900.0) == (100.0, 100.0)
    assert quartz_to_appkit((100.0, 100.0), primary_height=900.0) == (100.0, 800.0)
    # Window-local to Quartz and back preserves title-bar/content origin offsets.
    bounds = Rect(100, 120, 400, 300)
    assert macos_module.window_local_to_quartz(bounds, (10, 20)) == (110, 140)
    assert macos_module.window_local_to_quartz(bounds, (10, 20), content_origin=(0, 28)) == (
        110,
        168,
    )
    assert macos_module.quartz_to_window_local(bounds, (110, 168), content_origin=(0, 28)) == (
        10,
        20,
    )
    with pytest.raises(FrameBoundsError):
        macos_module.window_local_to_quartz(bounds, (500, 0))
    # Retina 2x pixel -> window point exact floor formula.
    assert macos_module.retina_pixel_to_window_point(
        (0, 0), screenshot_size=(800, 600), driver_size=(400, 300)
    ) == (0, 0)
    assert macos_module.retina_pixel_to_window_point(
        (799, 599), screenshot_size=(800, 600), driver_size=(400, 300)
    ) == (399, 299)
    assert macos_module.retina_pixel_to_window_point(
        (401, 201), screenshot_size=(800, 600), driver_size=(400, 300)
    ) == (200, 100)
    # 1x external offset/mixed scale and scaled modes remain exact.
    for sw, sh, dw, dh, px, py in (
        (1920, 1080, 1920, 1080, 100, 100),
        (1600, 1200, 1280, 960, 800, 600),
        (1500, 1000, 1000, 667, 500, 333),
    ):
        mapped = macos_module.retina_pixel_to_window_point(
            (px, py), screenshot_size=(sw, sh), driver_size=(dw, dh)
        )
        assert 0 <= mapped[0] < dw and 0 <= mapped[1] < dh


def _window_info_for_geometry() -> WindowInfo:
    return WindowInfo(
        window_id=77,
        pid=4321,
        pid_start_ticks=1,
        title="Records",
        title_fingerprint=hashlib.sha256(b"Records").hexdigest(),
        bounds=Rect(100, 120, 400, 300),
        app_name="Records",
        boot_id="boot-1",
        display_fingerprint="fp",
        scale=2.0,
        bundle_id="com.example.Records",
        launch_time_ns=1,
        cua_window_id=77,
        cua_pid=4321,
        display_id=1,
        ax_role="AXWindow",
    )


def _retina_layout() -> DisplayLayout:
    return DisplayLayout(
        monitors=(
            DisplayMonitor(
                name="Built-in Retina",
                x=0,
                y=0,
                width=1440,
                height=900,
                primary=True,
                scale=2.0,
            ),
        ),
        width=1440,
        height=900,
        scale=2.0,
        fingerprint="",
        origin_x=0,
        origin_y=0,
        units="macos_points",
    )


def test_snapshot_geometry_retina_and_mixed_scale_spanning() -> None:
    window = _window_info_for_geometry()
    layout = _retina_layout()
    image = RawImage(width=800, height=600, pixels=b"\x00" * (800 * 600 * 3), channels=3)
    structured = {
        "window_bounds": {"x": 100, "y": 120, "width": 400, "height": 300},
        "coordinate_frame": "window",
        "screenshot_frame_valid": True,
        "frame_scale": 2.0,
        "screenshot_width": 800,
        "screenshot_height": 600,
    }
    geometry = validate_snapshot_geometry(
        structured=structured, window=window, layout=layout, raw_image=image
    )
    assert isinstance(geometry, SnapshotGeometry)
    assert geometry.screenshot_width == 800 and geometry.driver_width == 400
    assert geometry.frame_scale == 2.0
    # 1x screenshot under a 2x display is rejected as uncertain.
    bad = dict(structured)
    bad["frame_scale"] = 1.0
    with pytest.raises(PlatformBlockedError):
        validate_snapshot_geometry(
            structured=bad,
            window=window,
            layout=layout,
            raw_image=RawImage(800, 600, b"\x00" * 800 * 600 * 3, 3),
        )
    # Wrong screenshot pixels vs metadata rejected.
    with pytest.raises(PlatformUnavailable):
        validate_snapshot_geometry(
            structured=structured,
            window=window,
            layout=layout,
            raw_image=RawImage(400, 300, b"\x00" * 400 * 300 * 3, 3),
        )
    # Missing frame validity or non-window coordinate frame rejected.
    for key, value in (("screenshot_frame_valid", False), ("coordinate_frame", "screen")):
        copy = dict(structured)
        copy[key] = value
        with pytest.raises(PlatformBlockedError):
            validate_snapshot_geometry(
                structured=copy, window=window, layout=layout, raw_image=image
            )
    # A window spanning mixed-scale displays is rejected.
    mixed = DisplayLayout(
        monitors=(
            DisplayMonitor("Built-in", 0, 0, 800, 600, primary=True, scale=2.0),
            DisplayMonitor("External", 800, 0, 800, 600, primary=False, scale=1.0),
        ),
        width=1600,
        height=600,
        scale=2.0,
        fingerprint="",
        origin_x=0,
        origin_y=0,
        units="macos_points",
    )
    spanning = replace(window, bounds=Rect(600, 120, 400, 300))
    with pytest.raises(PlatformBlockedError):
        validate_snapshot_geometry(
            structured={
                **structured,
                "window_bounds": {"x": 600, "y": 120, "width": 400, "height": 300},
            },
            window=spanning,
            layout=mixed,
            raw_image=image,
        )
    # Driver-region to image mapping is exact for 2x and rejects unaligned.
    transform = FrameTransform(
        window_width=800,
        window_height=600,
        driver_width=400,
        driver_height=300,
        encoded_width=800,
        encoded_height=600,
        scale=2.0,
        driver_units="window_pixels",
    )
    assert macos_module._image_region_for_driver_region(transform, Rect(10, 20, 30, 40)) == Rect(
        20, 40, 60, 80
    )
    with pytest.raises(FrameBoundsError):
        macos_module._image_region_for_driver_region(
            replace(transform, driver_width=333), Rect(1, 1, 3, 3)
        )


def test_cua_driver_parses_macos_retina_snapshot_and_fences_point_input() -> None:
    probe, _host = _probe(fixture_anchor_verified=True)
    driver = CuaDriver(probe=probe, start_watcher=False)
    window = _window_info_for_geometry()
    layout = _retina_layout()
    image = RawImage(width=800, height=600, pixels=b"\x7f" * (800 * 600 * 3), channels=3)
    png = encode_png(image)
    structured = {
        "snapshot_id": "snap-1",
        "window_id": 77,
        "pid": 4321,
        "window_title": "Records",
        "window_bounds": {"x": 100, "y": 120, "width": 400, "height": 300},
        "coordinate_frame": "window",
        "screenshot_frame_valid": True,
        "frame_scale": 2.0,
        "screenshot_width": 800,
        "screenshot_height": 600,
        "elements": [],
    }
    result = CuaToolResult(
        tool="get_window_state",
        ok=True,
        structured=structured,
        text="",
        images=(CuaImage(mime_type="image/png", data=png, width=800, height=600),),
        refusal_code=None,
        error_code=None,
        effect=None,
    )
    parsed = driver._parse_state(result, window, layout, include_screenshot=True)
    assert parsed.transform is not None
    assert parsed.transform.window_width == 800
    assert parsed.transform.driver_width == 400
    assert parsed.transform.driver_height == 300
    assert parsed.transform.driver_units == "window_pixels"
    assert parsed.transform.map_pixel(0, 0) == (0, 0)
    assert parsed.transform.map_pixel(401, 201) == (200, 100)
    assert parsed.snapshot.screenshot_frame_valid is True
    assert parsed.metrics is not None and parsed.metrics.scale == 2.0
    frame_id = "frame-retina"
    driver._frames[frame_id] = StoredFrame(
        frame_id=frame_id,
        frame=parsed.transform.to_contract_frame(frame_id),
        transform=parsed.transform,
        metrics=parsed.metrics,
        raw_image=parsed.raw_image,
    )
    # Coordinate clicks require fixture anchor and injection separation checks.
    assert driver.approve_point_anchor(frame_id, (401, 201), (200, 100)) is True
    probe.mark_fixture_anchor_verified(False)
    assert driver.approve_point_anchor(frame_id, (401, 201), (200, 100)) is False


# ---------------------------------------------------------------------------
# Watchdog, heartbeat, priority stop and unknown input origin
# ---------------------------------------------------------------------------


def _started_watch(
    host: ProbeHost, **kwargs: Any
) -> tuple[MacOSWatchdog, StopController, threading.Event]:
    controller = StopController()
    source = MacOSWatchdog(host, **kwargs)
    from deskagent.drivers.desktop.watcher import InputWatcher

    watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
    watcher.start()
    host.on_notification("test_watcher_close", lambda _m: None)
    # Return the watcher through the event for tests; caller closes.
    return source, controller, threading.Event()


def test_native_watchdog_heartbeat_timeout_and_tap_failure() -> None:
    host = ProbeHost()
    probe = MacOSProbe(bridge=host)
    controller = StopController()
    from deskagent.drivers.desktop.watcher import InputWatcher

    source = MacOSWatchdog(host, heartbeat_timeout_s=0.08)
    watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
    watcher.start()
    try:
        assert watcher.health().healthy
        host.emit("heartbeat", {"seq": 1, "tap_healthy": True, "tap_enabled": True})
        assert watcher.health().healthy
        # Stop heartbeats: after ~two missed intervals the supervisor revokes.
        deadline = time.monotonic() + 1.5
        while not _stopped(controller) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert _stopped(controller)
        assert controller.reason in (StopReason.WATCHDOG_TIMEOUT, StopReason.WATCHDOG_LOST)
        assert watcher.health().healthy is False
    finally:
        watcher.close()

    # Permission loss / tap disabled heartbeat trips immediately via health poll.
    for bad in (
        {
            "tap_healthy": False,
            "tap_enabled": True,
            "listen_access": True,
            "session_unlocked": True,
        },
        {
            "tap_healthy": True,
            "tap_enabled": False,
            "listen_access": True,
            "session_unlocked": True,
        },
        {
            "tap_healthy": True,
            "tap_enabled": True,
            "listen_access": False,
            "session_unlocked": True,
        },
    ):
        host = ProbeHost()
        controller = StopController()
        source = MacOSWatchdog(host, heartbeat_timeout_s=0.3)
        watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
        watcher.start()
        try:
            host.emit("heartbeat", {"seq": 1, **bad})
            deadline = time.monotonic() + 0.5
            while not _stopped(controller) and time.monotonic() < deadline:
                time.sleep(0.005)
            assert _stopped(controller)
        finally:
            watcher.close()
    # Bridge disconnect fails closed with IPC_DISCONNECT.
    host = ProbeHost()
    controller = StopController()
    source = MacOSWatchdog(host, heartbeat_timeout_s=1.0)
    watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
    watcher.start()
    try:
        host.disconnect("host_closed")
        deadline = time.monotonic() + 0.5
        while not _stopped(controller) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert _stopped(controller) and controller.reason == StopReason.IPC_DISCONNECT
    finally:
        watcher.close()
    assert probe.capabilities().available


def test_native_watchdog_escape_agent_origin_and_approval_fence() -> None:
    host = ProbeHost()
    controller = StopController()
    source = MacOSWatchdog(host, heartbeat_timeout_s=1.0)
    from deskagent.drivers.desktop.watcher import InputWatcher

    watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
    watcher.start()
    try:
        source.register_pending_agent_operation("op-1")
        # Known agent event with verified origin and matching pending op is ignored.
        host.emit(
            "event",
            {
                "type": "click",
                "origin": "agent",
                "verified_origin": True,
                "pending_operation_id": "op-1",
                "input_ns": time.monotonic_ns(),
            },
        )
        time.sleep(0.03)
        assert not _stopped(controller)
        # Same shape with unknown source or without matching pending op stops.
        source.clear_pending_agent_operation("op-1")
        host.emit(
            "event",
            {
                "type": "click",
                "origin": "agent",
                "verified_origin": True,
                "pending_operation_id": "op-1",
            },
        )
        deadline = time.monotonic() + 0.5
        while not _stopped(controller) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert _stopped(controller) and controller.reason == StopReason.UNKNOWN_INPUT_ORIGIN
    finally:
        watcher.close()

    # Escape always stops even when approval-mode fencing suppresses typing.
    host = ProbeHost()
    controller = StopController()
    approval_fenced = {"value": True}
    source = MacOSWatchdog(
        host,
        heartbeat_timeout_s=1.0,
        approval_mode_fenced=lambda: approval_fenced["value"],
    )
    watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
    watcher.start()
    try:
        host.emit("event", {"type": "key", "origin": "physical"})
        time.sleep(0.03)
        assert not _stopped(controller)
        host.emit(
            "event", {"type": "escape", "origin": "physical", "input_ns": time.monotonic_ns()}
        )
        deadline = time.monotonic() + 0.5
        while not _stopped(controller) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert _stopped(controller) and controller.reason == StopReason.USER_ESCAPE
    finally:
        watcher.close()

    # Approval-suppressed ordinary key stops once fence is released.
    host = ProbeHost()
    controller = StopController()
    source = MacOSWatchdog(host, heartbeat_timeout_s=1.0, approval_mode_fenced=lambda: False)
    watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
    watcher.start()
    try:
        host.emit("event", {"type": "key", "origin": "physical"})
        deadline = time.monotonic() + 0.5
        while not _stopped(controller) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert _stopped(controller)
    finally:
        watcher.close()


def test_native_watchdog_priority_pipe_and_session_events() -> None:
    read_fd, write_fd = os.pipe()
    host = ProbeHost()
    host.priority_fd = read_fd  # type: ignore[attr-defined]
    controller = StopController()
    source = MacOSWatchdog(host, heartbeat_timeout_s=1.0, priority_fd=read_fd)
    from deskagent.drivers.desktop.watcher import InputWatcher

    watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
    watcher.start()
    try:
        os.write(write_fd, b"escape\n")
        deadline = time.monotonic() + 0.5
        while not _stopped(controller) and time.monotonic() < deadline:
            time.sleep(0.005)
        assert _stopped(controller) and controller.reason == StopReason.USER_ESCAPE
    finally:
        with contextlib.suppress(OSError):
            os.close(write_fd)
        watcher.close()
    for event_type, expected in (
        ("space_switch", StopReason.OTHER),
        ("display_change", StopReason.OTHER),
        ("lock", StopReason.DISPLAY_LOCK),
        ("sleep", StopReason.SYSTEM_SUSPEND),
        ("cua_relaunch", StopReason.OTHER),
        ("permission_lost", StopReason.WATCHDOG_LOST),
    ):
        host = ProbeHost()
        controller = StopController()
        source = MacOSWatchdog(host, heartbeat_timeout_s=1.0)
        watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
        watcher.start()
        try:
            host.emit("event", {"type": event_type, "origin": "system", "priority_stop": True})
            deadline = time.monotonic() + 0.5
            while not _stopped(controller) and time.monotonic() < deadline:
                time.sleep(0.005)
            assert _stopped(controller) and controller.reason == expected
        finally:
            watcher.close()


def test_watchdog_deterministic_clock_revalidation_and_start_failure() -> None:
    host = ProbeHost()
    controller = StopController()
    now = [100.0]
    source = MacOSWatchdog(host, heartbeat_timeout_s=0.5, clock=lambda: now[0])
    assert source.health().reason == "not_started"
    watcher = InputWatcher(source, controller=controller, poll_interval_ms=60000.0)
    watcher.start()
    try:
        assert source.health().healthy
        now[0] += 0.5
        assert source.health().healthy
        now[0] += 0.001
        timed = source.health()
        assert not timed.healthy and timed.reason == StopReason.WATCHDOG_TIMEOUT.value
        host.emit(
            "heartbeat",
            {
                "seq": 1,
                "tap_healthy": True,
                "tap_enabled": True,
                "listen_access": True,
                "session_unlocked": True,
            },
        )
        assert source.health().healthy
        host.emit(
            "heartbeat",
            {
                "seq": 0,
                "tap_healthy": True,
                "tap_enabled": True,
                "listen_access": True,
                "session_unlocked": True,
            },
        )
        replayed = source.health()
        assert not replayed.healthy and replayed.reason == StopReason.WATCHDOG_LOST.value
        host.input_tap = _input_tap(healthy=False)
        assert source.revalidate() is False
        assert source.health().healthy is False
        host.input_tap = _input_tap()
        assert source.ready_for_resume() is True
        assert source.health().healthy
    finally:
        watcher.close()
    assert source.health().reason == "closed"

    start_host = ProbeHost()
    start_host.watch_start_error = "tap_denied"
    start_controller = StopController()
    start_source = MacOSWatchdog(start_host, heartbeat_timeout_s=1.0)
    start_watcher = InputWatcher(start_source, controller=start_controller, poll_interval_ms=5.0)
    with pytest.raises(WatchdogUnavailable):
        start_watcher.start()
    assert start_controller.stopped
    assert start_controller.reason == StopReason.WATCHDOG_LOST
    assert start_source.fault_reason == "tap_denied"
    assert start_watcher.closed

    probe, probe_host = _probe()
    probe_watcher = probe.watch_input(StopController())
    try:
        assert probe_watcher.health().healthy
    finally:
        probe.close()
    assert not probe_host.alive


def test_priority_pipe_eof_and_invalid_descriptor_fail_closed() -> None:
    read_fd, write_fd = os.pipe()
    host = ProbeHost()
    controller = StopController()
    source = MacOSWatchdog(host, heartbeat_timeout_s=1.0, priority_fd=read_fd)
    watcher = InputWatcher(source, controller=controller, poll_interval_ms=5.0)
    watcher.start()
    try:
        os.close(write_fd)
        assert _wait_for(lambda: bool(controller.stopped))
        assert controller.reason == StopReason.IPC_DISCONNECT
    finally:
        watcher.close()
        with contextlib.suppress(OSError):
            os.close(read_fd)

    invalid_host = ProbeHost()
    invalid_controller = StopController()
    invalid_source = MacOSWatchdog(invalid_host, heartbeat_timeout_s=1.0, priority_fd=-1)
    invalid_watcher = InputWatcher(
        invalid_source, controller=invalid_controller, poll_interval_ms=5.0
    )
    try:
        with contextlib.suppress(WatchdogUnavailable):
            invalid_watcher.start()
        assert _wait_for(lambda: bool(invalid_controller.stopped))
        assert invalid_controller.reason == StopReason.IPC_DISCONNECT
    finally:
        invalid_watcher.close()


# ---------------------------------------------------------------------------
# Cua lifecycle / daemon relaunch and approval bridge
# ---------------------------------------------------------------------------


def test_cua_lifecycle_guard_closes_proxy_without_assuming_daemon_stopped() -> None:
    events: list[str] = []
    daemon = CuaDaemonGuard(on_relaunch=lambda: events.append("relaunched"))
    guard = CuaSessionGuard(daemon)

    class FakeClient:
        def close(self) -> None:
            events.append("proxy_closed")

    class Write:
        action_id = "write-1"

    class FakeController:
        def unreconciled_writes(self) -> tuple[Write, ...]:
            return (Write(),)

    class FakeDriver:
        def __init__(self) -> None:
            self._client: Any = FakeClient()
            self.controller = FakeController()

        def invalidate_session_state(self) -> int:
            events.append("handles_invalidated")
            return 4

    driver = FakeDriver()
    result = guard.stop_and_invalidate(driver)
    assert result["invalidated"] == 4
    assert result["proxy_closed"] is True
    assert result["daemon_may_survive"] is True
    assert result["fresh_session_required"] is True
    assert result["unreconciled"] == ["write-1"]
    assert getattr(driver, "_client", None) is None
    assert events[:2] == ["handles_invalidated", "proxy_closed"]
    # A new session token is required; Cua app relaunch while worker alive trips stop.
    with pytest.raises(CuaVerificationError):
        daemon.require_fresh_session()
    daemon.note_session_started("fresh-session-token")
    daemon.require_fresh_session()  # no exception after fresh token
    daemon.observe_cua_relaunch()
    assert daemon.relaunch_count == 1
    assert "relaunched" in events
    assert daemon.fresh_session_required is True
    with pytest.raises(CuaVerificationError):
        daemon.note_session_started("")


def test_cua_driver_invalidate_session_state_requires_fresh_session() -> None:
    probe, _host = _probe()
    driver = CuaDriver(probe=probe, start_watcher=False)
    old_session = driver.session_id
    snapshot = driver.handles.issue_snapshot(
        pid=4321,
        window_id=77,
        snapshot_id="snap-invalidate",
        elements=[
            {
                "element_token": "s12345678:1",
                "role": "AXButton",
                "label": "Run",
                "actions": ["click"],
                "visible": True,
                "enabled": True,
            }
        ],
        total_elements=1,
        truncated=False,
        capture_id=None,
        title="Records",
        window_width=400,
        window_height=300,
        driver_width=400,
        driver_height=300,
        scale=1.0,
        coordinate_frame="window",
        screenshot_frame_valid=True,
    )
    assert len(snapshot.handles) == 1
    count = driver.invalidate_session_state()
    assert count == 1
    assert driver.session_id != old_session
    assert driver.handles.session_id == driver.session_id
    assert driver.handles.current(4321, 77) is None
    assert driver.last_observation is None
    assert driver.last_window is None and driver.last_layout is None


def test_cua_daemon_guard_generation_and_missing_client_stop() -> None:
    events: list[str] = []
    daemon = CuaDaemonGuard(on_relaunch=lambda: events.append("relaunch"))
    guard = CuaSessionGuard(daemon)
    assert daemon.generation == 0
    initial_fresh = daemon.fresh_session_required
    assert initial_fresh is True
    with pytest.raises(CuaVerificationError):
        daemon.require_fresh_session()
    with pytest.raises(CuaVerificationError):
        daemon.note_session_started("")
    daemon.note_session_started("token-1")
    daemon.require_fresh_session()
    fresh_after_start = daemon.fresh_session_required
    assert fresh_after_start is False

    class NoClientDriver:
        controller = None

    result = guard.stop_and_invalidate(NoClientDriver())
    assert result == {
        "invalidated": 0,
        "proxy_closed": True,
        "daemon_may_survive": True,
        "fresh_session_required": True,
        "unreconciled": [],
    }
    assert daemon.generation == 1
    after_stop_proxy = daemon.proxy_closed
    after_stop_fresh = daemon.fresh_session_required
    assert after_stop_proxy and after_stop_fresh
    with pytest.raises(CuaVerificationError):
        daemon.require_fresh_session()
    daemon.note_session_started("token-2")
    daemon.require_fresh_session()
    assert daemon.generation == 1

    daemon.observe_cua_relaunch()
    assert daemon.generation == 2 and daemon.relaunch_count == 1
    assert events == ["relaunch"]
    after_relaunch_fresh = daemon.fresh_session_required
    after_relaunch_proxy = daemon.proxy_closed
    after_relaunch_daemon = daemon.daemon_may_survive
    assert after_relaunch_fresh and after_relaunch_proxy and after_relaunch_daemon
    with pytest.raises(CuaVerificationError):
        daemon.require_fresh_session()
    daemon.note_session_started("token-3")
    daemon.require_fresh_session()

    class ClientWithoutClose:
        pass

    class DriverWithoutClose:
        _client = ClientWithoutClose()
        controller = None

    second = guard.stop_and_invalidate(DriverWithoutClose())
    assert second["proxy_closed"] is True and second["fresh_session_required"] is True
    assert second["invalidated"] == 0 and second["unreconciled"] == []
    assert daemon.generation == 3


def test_cua_parse_state_rejects_mismatched_metadata_and_bad_screenshots() -> None:
    probe, _host = _probe(fixture_anchor_verified=True)
    driver = CuaDriver(probe=probe, start_watcher=False)
    window = _window_info_for_geometry()
    layout = _retina_layout()
    image = RawImage(width=800, height=600, pixels=b"\x7f" * (800 * 600 * 3), channels=3)
    png = encode_png(image)
    base: dict[str, Any] = {
        "snapshot_id": "snap-1",
        "window_id": 77,
        "pid": 4321,
        "window_title": "Records",
        "window_bounds": {"x": 100, "y": 120, "width": 400, "height": 300},
        "coordinate_frame": "window",
        "screenshot_frame_valid": True,
        "frame_scale": 2.0,
        "screenshot_width": 800,
        "screenshot_height": 600,
        "elements": [],
    }

    def make_result(
        structured: dict[str, Any],
        images: tuple[CuaImage, ...] | None = None,
    ) -> CuaToolResult:
        chosen = (
            (CuaImage(mime_type="image/png", data=png, width=800, height=600),)
            if images is None
            else images
        )
        return CuaToolResult(
            tool="get_window_state",
            ok=True,
            structured=structured,
            text="",
            images=chosen,
            refusal_code=None,
            error_code=None,
            effect=None,
        )

    missing = object()
    cases: tuple[tuple[str, Any, type[Exception]], ...] = (
        ("window_id", 78, DesktopMismatchError),
        ("pid", 9999, DesktopMismatchError),
        ("window_title", "Other", DesktopMismatchError),
        ("window_title", missing, DesktopMismatchError),
        (
            "window_bounds",
            {"x": 101, "y": 120, "width": 400, "height": 300},
            DesktopMismatchError,
        ),
        ("snapshot_id", "", DesktopUnavailable),
        ("snapshot_id", missing, DesktopUnavailable),
        ("coordinate_frame", "screen", DesktopBlockedError),
        ("screenshot_frame_valid", False, DesktopBlockedError),
        ("frame_scale", 1.0, DesktopBlockedError),
        ("elements", "not-a-list", DesktopUnavailable),
        ("observations", "not-a-list", DesktopUnavailable),
    )
    for key, value, expected in cases:
        structured = dict(base)
        if value is missing:
            structured.pop(key, None)
        else:
            structured[key] = value
        with pytest.raises(expected):
            driver._parse_state(make_result(structured), window, layout, include_screenshot=True)

    with pytest.raises(DesktopBlockedError):
        driver._parse_state(
            make_result(dict(base), images=()), window, layout, include_screenshot=True
        )
    with pytest.raises(DesktopBlockedError):
        driver._parse_state(
            make_result(
                dict(base),
                images=(CuaImage(mime_type="image/jpeg", data=png, width=800, height=600),),
            ),
            window,
            layout,
            include_screenshot=True,
        )
    with pytest.raises(DesktopBlockedError):
        driver._parse_state(
            make_result(
                dict(base),
                images=(CuaImage(mime_type="image/png", data=b"notpng", width=800, height=600),),
            ),
            window,
            layout,
            include_screenshot=True,
        )
    mismatched = dict(base)
    mismatched["screenshot_width"] = 400
    mismatched["screenshot_height"] = 300
    with pytest.raises(DesktopBlockedError):
        driver._parse_state(make_result(mismatched), window, layout, include_screenshot=True)

    readback = {
        key: value
        for key, value in base.items()
        if key not in ("screenshot_width", "screenshot_height")
    }
    parsed = driver._parse_state(
        make_result(readback, images=()), window, layout, include_screenshot=False
    )
    assert parsed.transform is None and parsed.metrics is None
    assert parsed.snapshot.window_width == 400 and parsed.snapshot.driver_width == 400


def test_approval_requester_validates_nonce_expiry_and_fields() -> None:
    host = ProbeHost()
    display = ApprovalDisplay(
        operation="desktop.select",
        account="records@example.test",
        recipient="records@example.test",
        target="Record #102",
        diff="select record",
        amount=None,
        resolved_values={"record": 102},
        resource_version=3,
        policy_revision=1,
        task_id="task-1",
        epoch=1,
    )
    prompt = ApprovalPrompt(
        prompt_id="prompt-1",
        display=display,
        nonce="nonce-secret",
        expires_ns=10_000,
        operation_digest="opdigest",
        intent_digest="intdigest",
    )
    requester = MacApprovalRequester(host)
    digest = hashlib.sha256(b"nonce-secret").hexdigest()
    host.approve_response = {
        "ok": True,
        "nonce_sha256": digest,
        "prompt_id": "prompt-1",
        "approved": True,
        "expired": False,
        "epoch": 1,
    }
    assert requester.request(prompt, now_ns=1) is True
    sent = host.calls[-1]
    assert sent[0] == "approve"
    assert sent[1]["display"]["operation"] == "desktop.select"
    assert sent[1]["nonce_sha256"] == digest
    assert sent[1]["expires_ns"] == 10_000
    # Expired prompts are denied before any host interaction.
    calls_before = len(host.calls)
    assert requester.request(prompt, now_ns=20_000) is False
    assert len(host.calls) == calls_before
    # Denial and expiry responses return False; nonce mismatch fails closed.
    host.approve_response = {**host.approve_response, "approved": False}
    assert requester.request(prompt, now_ns=2) is False
    host.approve_response = {**host.approve_response, "approved": True, "expired": True}
    assert requester.request(prompt, now_ns=2) is False
    host.approve_response = {**host.approve_response, "expired": False, "nonce_sha256": "0" * 64}
    with pytest.raises(ApprovalBridgeError):
        requester.request(prompt, now_ns=2)
    host.approve_response = {**host.approve_response, "nonce_sha256": digest, "prompt_id": "other"}
    with pytest.raises(ApprovalBridgeError):
        requester.request(prompt, now_ns=2)


def test_approval_requester_rejects_malformed_prompts_and_bridge_failures() -> None:
    host = ProbeHost()
    requester = MacApprovalRequester(host)
    display = ApprovalDisplay(
        operation="desktop.select",
        account="records@example.test",
        recipient="records@example.test",
        target="Record #102",
        diff="select record",
        amount=None,
        resolved_values={"record": 102},
        resource_version=3,
        policy_revision=1,
        task_id="task-1",
        epoch=1,
    )
    prompt = ApprovalPrompt(
        prompt_id="prompt-1",
        display=display,
        nonce="nonce-secret",
        expires_ns=1000,
        operation_digest="opdigest",
        intent_digest="intdigest",
    )
    digest = hashlib.sha256(b"nonce-secret").hexdigest()
    valid_response = {
        "ok": True,
        "nonce_sha256": digest,
        "prompt_id": "prompt-1",
        "approved": True,
        "expired": False,
        "epoch": 1,
    }
    host.approve_response = {**valid_response, "ok": False}
    with pytest.raises(ApprovalBridgeError):
        requester.request(prompt, now_ns=1)
    host.fail_kinds.add("approve")
    host.approve_response = dict(valid_response)
    with pytest.raises(BridgeClosed):
        requester.request(prompt, now_ns=1)
    host.fail_kinds.clear()
    for bad_response in (
        {**valid_response, "approved": "yes"},
        {**valid_response, "approved": None},
    ):
        host.approve_response = bad_response
        with pytest.raises(ApprovalBridgeError):
            requester.request(prompt, now_ns=1)
    host.approve_response = {**valid_response, "epoch": 99}
    assert requester.request(prompt, now_ns=1) is False

    calls_before = len(host.calls)
    for bad_display in (
        replace(display, operation="  "),
        replace(display, account=""),
        replace(display, target=""),
        replace(display, task_id=""),
        replace(display, epoch=-1),
    ):
        bad_prompt = replace(prompt, display=bad_display)
        with pytest.raises(ApprovalBridgeError):
            requester.request(bad_prompt, now_ns=1)
    with pytest.raises(ApprovalBridgeError):
        requester.request(replace(prompt, expires_ns=0), now_ns=1)
    with pytest.raises(ApprovalBridgeError):
        requester.request(cast(Any, "not-a-prompt"), now_ns=1)
    assert len(host.calls) == calls_before

    host.approve_response = dict(valid_response)
    assert requester.request(prompt, now_ns=999) is True
    sent_body = host.calls[-1][1]
    assert "nonce-secret" not in json.dumps(sent_body)
    assert sent_body["nonce_sha256"] == digest


# ---------------------------------------------------------------------------
# APFS workspace hardening
# ---------------------------------------------------------------------------


def test_apfs_volume_contract_disables_drafts_when_any_guarantee_missing(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    good = probe_volume_contract(
        root,
        host_info={
            "volume_id": "VOL-APFS",
            "apfs": True,
            "case_sensitive": False,
            "unicode_normalization_insensitive": True,
            "alias_detection": True,
        },
    )
    assert good.apfs is True
    assert good.create_only_links is True  # real Linux file system probe
    assert good.directory_sync is True
    assert good.drafts_enabled is True
    for override in (
        {"apfs": False},
        {"volume_id": ""},
        {"alias_detection": False},
        {"case_sensitive": True, "alias_detection": True},
    ):
        info = {
            "volume_id": "VOL-APFS",
            "apfs": True,
            "case_sensitive": False,
            "unicode_normalization_insensitive": True,
            "alias_detection": True,
        }
        info.update(override)
        contract = probe_volume_contract(root, host_info=info)
        expected = not (
            override.get("apfs") is False
            or override.get("volume_id") == ""
            or override.get("alias_detection") is False
        )
        assert contract.drafts_enabled is expected
        if not contract.drafts_enabled:
            guard = APFSWorkspaceGuard(contract)
            with pytest.raises(DraftDisabledError):
                guard.require_drafts()
    with_fs_failure = probe_volume_contract(
        root,
        host_info={
            "volume_id": "VOL-APFS",
            "apfs": True,
            "case_sensitive": False,
            "unicode_normalization_insensitive": True,
            "alias_detection": True,
        },
        fs_probe={"create_only_links": False, "directory_sync": True},
    )
    assert with_fs_failure.drafts_enabled is False
    assert "create_only_links_unverified" in with_fs_failure.reasons
    sync_failure = probe_volume_contract(
        root,
        host_info={
            "volume_id": "VOL-APFS",
            "apfs": True,
            "case_sensitive": False,
            "unicode_normalization_insensitive": True,
            "alias_detection": True,
        },
        fs_probe={"create_only_links": True, "directory_sync": False},
    )
    assert sync_failure.drafts_enabled is False
    assert "directory_sync_unverified" in sync_failure.reasons


def test_apfs_case_unicode_collisions_and_finder_alias_refusal(tmp_path: Path) -> None:
    assert collision_key("Café.txt") == collision_key("cafe\u0301.TXT")
    assert find_case_unicode_collisions(["Report.txt", "report.txt"]) == [
        ("Report.txt", "report.txt")
    ]
    assert find_case_unicode_collisions(["a.txt", "b.txt"]) == []
    assert len(find_case_unicode_collisions(["Café.txt", "Cafe\u0301.txt"])) == 1
    contract = APFSContract(
        path=str(tmp_path),
        volume_id="VOL-1",
        apfs=True,
        case_sensitive=False,
        unicode_normalization_insensitive=True,
        create_only_links=True,
        directory_sync=True,
        alias_detection=True,
        drafts_enabled=True,
    )
    guard = APFSWorkspaceGuard(contract)
    with pytest.raises(DraftDisabledError):
        guard.check_name("Report.txt", ["report.txt"])
    with pytest.raises(DraftDisabledError):
        guard.check_name("Café.txt", ["cafe\u0301.txt"])
    guard.check_name("Report.txt", ["other.txt"])
    # Symlink and Finder alias xattrs are rejected without resolving aliases.
    root = tmp_path / "aliases"
    root.mkdir(mode=0o700)
    (root / "real.txt").write_text("x", encoding="utf-8")
    (root / "link").symlink_to(root / "real.txt")
    (root / "alias").write_text("bookmark", encoding="utf-8")
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert is_finder_alias(dir_fd, "link") is True
        assert (
            is_finder_alias(
                dir_fd,
                "alias",
                xattr_lister=lambda _fd, name: ["com.apple.FinderInfo"] if name == "alias" else [],
            )
            is True
        )
        assert (
            is_finder_alias(
                dir_fd,
                "real.txt",
                xattr_lister=lambda _fd, _name: [],
            )
            is False
        )
        with pytest.raises(DraftDisabledError):
            guard.inspect_dir_fd(dir_fd)
    finally:
        os.close(dir_fd)
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir(mode=0o700)
    (clean_dir / "real.txt").write_text("x", encoding="utf-8")
    clean_fd = os.open(clean_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        guard.inspect_dir_fd(clean_fd)
    finally:
        os.close(clean_fd)
    # Duplicate case/unicode entries make the workspace ambiguous and disable drafts.
    collision_dir = tmp_path / "collision"
    collision_dir.mkdir(mode=0o700)
    (collision_dir / "Report.txt").write_text("a", encoding="utf-8")
    (collision_dir / "report.txt").write_text("b", encoding="utf-8")
    fd2 = os.open(collision_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if len(os.listdir(fd2)) == 2:  # the default Mac volume keeps only one of them
            with pytest.raises(DraftDisabledError):
                guard.inspect_dir_fd(fd2)
    finally:
        os.close(fd2)


@pytest.mark.skipif(sys.platform != "darwin", reason="needs Finder metadata")
@pytest.mark.xfail(strict=True, reason="is_finder_alias cannot read xattrs on macOS")
def test_real_finder_alias_metadata_is_detected(tmp_path: Path) -> None:
    alias = tmp_path / "alias"
    alias.write_text("bookmark", encoding="utf-8")
    finder_info = b"alisMACS\x80\x00".ljust(32, b"\0").hex()
    subprocess.run(["xattr", "-wx", "com.apple.FinderInfo", finder_info, str(alias)], check=True)
    dir_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert is_finder_alias(dir_fd, "alias") is True
    finally:
        os.close(dir_fd)


def test_hardened_workspace_disables_drafts_and_blocks_alias(tmp_path: Path) -> None:
    root = tmp_path / "hw"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    drafts = root / "drafts"
    drafts.mkdir(mode=0o700)
    os.chmod(drafts, 0o700)
    workspace = Workspace(WorkspaceDescriptor(id="ws-1", root=root))
    enabled_contract = APFSContract(
        path=str(root),
        volume_id="VOL-1",
        apfs=True,
        case_sensitive=False,
        unicode_normalization_insensitive=True,
        create_only_links=True,
        directory_sync=True,
        alias_detection=True,
        drafts_enabled=True,
    )
    hardened = HardenedWorkspace(workspace, APFSWorkspaceGuard(enabled_contract))
    result = hardened.create_draft("drafts/note.txt", "hello")
    assert result.created is True
    # Duplicate case variant is refused by the collision guard.
    with pytest.raises(DraftDisabledError):
        hardened.create_draft("drafts/NOTE.txt", "world")
    disabled = APFSContract(
        path=str(root),
        volume_id="VOL-1",
        apfs=True,
        case_sensitive=False,
        unicode_normalization_insensitive=True,
        create_only_links=False,
        directory_sync=True,
        alias_detection=True,
        drafts_enabled=False,
        reasons=("create_only_links_unverified",),
    )
    with pytest.raises(DraftDisabledError):
        HardenedWorkspace(workspace, APFSWorkspaceGuard(disabled)).create_draft(
            "drafts/another.txt", "text"
        )
    (root / "alias").symlink_to(root / "drafts" / "note.txt")
    with pytest.raises(DraftDisabledError):
        HardenedWorkspace(workspace, APFSWorkspaceGuard(enabled_contract))
    workspace.close()


def test_apfs_volume_probe_path_and_link_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = {
        "volume_id": "VOL-APFS",
        "apfs": True,
        "case_sensitive": False,
        "unicode_normalization_insensitive": True,
        "alias_detection": True,
    }
    with pytest.raises(DraftDisabledError):
        probe_volume_contract("relative/workspace", host_info=info)
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    os.chmod(real, 0o700)
    missing = probe_volume_contract(tmp_path / "missing", host_info=info)
    assert missing.drafts_enabled is False
    assert "workspace_path_invalid" in missing.reasons
    assert "create_only_links_unverified" in missing.reasons
    assert "directory_sync_unverified" in missing.reasons
    link_dir = tmp_path / "link-dir"
    link_dir.symlink_to(real, target_is_directory=True)
    linked = probe_volume_contract(link_dir, host_info=info)
    assert linked.drafts_enabled is False and "workspace_path_invalid" in linked.reasons
    unknown_volume = probe_volume_contract(real)
    assert unknown_volume.drafts_enabled is False
    for reason in ("volume_identity_unknown", "not_apfs", "alias_detection_unavailable"):
        assert reason in unknown_volume.reasons

    # Safe create-only link capability returns False when a duplicate link succeeds.
    original_link = os.link
    calls: list[int] = []

    def duplicate_link(
        src: Any,
        dst: Any,
        *,
        src_dir_fd: int | None = None,
        dst_dir_fd: int | None = None,
        follow_symlinks: bool = True,
    ) -> None:
        if not calls:
            calls.append(1)
            original_link(
                src,
                dst,
                src_dir_fd=src_dir_fd,
                dst_dir_fd=dst_dir_fd,
                follow_symlinks=follow_symlinks,
            )
            return
        return

    with monkeypatch.context() as context:
        context.setattr(os, "link", duplicate_link)
        duplicate = probe_volume_contract(real, host_info=info)
    assert duplicate.create_only_links is False
    assert duplicate.drafts_enabled is False
    assert "create_only_links_unverified" in duplicate.reasons

    def unsupported_link(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        raise OSError("hard links unsupported")

    with monkeypatch.context() as context:
        context.setattr(os, "link", unsupported_link)
        unsupported = probe_volume_contract(real, host_info=info)
    assert unsupported.create_only_links is False
    assert unsupported.drafts_enabled is False
    assert "create_only_links_unverified" in unsupported.reasons


def test_hardened_workspace_nested_links_and_invalid_names(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    drafts = root / "drafts"
    drafts.mkdir(mode=0o700)
    workspace = Workspace(WorkspaceDescriptor(id="ws-nested", root=root))
    contract = APFSContract(
        path=str(root),
        volume_id="VOL-1",
        apfs=True,
        case_sensitive=False,
        unicode_normalization_insensitive=True,
        create_only_links=True,
        directory_sync=True,
        alias_detection=True,
        drafts_enabled=True,
    )
    guard = APFSWorkspaceGuard(contract)
    for bad_name in ("", "a/b", ".", ".."):
        with pytest.raises(DraftDisabledError):
            guard.check_name(bad_name, [])
        with pytest.raises(DraftDisabledError):
            is_finder_alias(-1, bad_name)
    guard.check_name("note.txt", ["other.txt"])
    with pytest.raises(ValueError):
        find_case_unicode_collisions(["ok", ""])
    with pytest.raises(DraftDisabledError):
        APFSWorkspaceGuard(cast(Any, object()))

    hardened = HardenedWorkspace(workspace, guard)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (root / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(DraftDisabledError):
        hardened.create_draft("linked/escape.txt", "x")
    assert not (outside / "escape.txt").exists()
    (root / "linked").unlink()
    (drafts / "alias-link").symlink_to(drafts)
    with pytest.raises(DraftDisabledError):
        hardened.create_draft("drafts/note.txt", "hello")
    (drafts / "alias-link").unlink()
    created = hardened.create_draft("drafts/note.txt", "hello")
    assert created.created is True

    dir_fd = os.open(drafts, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert (
            is_finder_alias(
                dir_fd,
                "note.txt",
                xattr_lister=lambda _fd, _name: ["com.apple.finderinfo"],
            )
            is True
        )
        assert is_finder_alias(dir_fd, "missing.txt") is False
    finally:
        os.close(dir_fd)

    root_link = tmp_path / "root-link"
    root_link.symlink_to(root, target_is_directory=True)

    class RootOnlyWorkspace:
        def __init__(self, root: Path) -> None:
            self.descriptor = WorkspaceDescriptor(id="ws-link", root=root)

    with pytest.raises(DraftDisabledError):
        HardenedWorkspace(RootOnlyWorkspace(root_link), guard)
    workspace.close()


# ---------------------------------------------------------------------------
# Packaging scripts, Xcode project and Swift host static contracts
# ---------------------------------------------------------------------------


def test_swift_host_sources_xcode_project_and_plists_are_present_and_pinned() -> None:
    import plistlib

    swift_files = [
        "App.swift",
        "Bridge.swift",
        "Permissions.swift",
        "WindowProbe.swift",
        "InputWatch.swift",
        "Approval.swift",
        "KeyStore.swift",
    ]
    mac_dir = REPO_ROOT / "mac"
    for name in swift_files:
        text = (mac_dir / "DeskAgent" / name).read_text(encoding="utf-8")
        assert "import Foundation" in text or "import AppKit" in text
    bridge = (mac_dir / "DeskAgent" / "Bridge.swift").read_text(encoding="utf-8")
    assert "64 * 1024" in bridge and "nonceBytes = 32" in bridge
    assert "signalPriorityStop" in bridge and "writeControlFrame" in bridge
    assert "DESKAGENT_CONTROL_FD" in bridge and "signal(SIGPIPE, SIG_IGN)" in bridge
    assert "heartbeatInterval: TimeInterval = 0.25" in bridge
    assert "BridgeSelfTest" in bridge and "closeDescriptorsAtExecForSelfTest" in bridge
    assert "priority_stop_ack" in bridge and "waitForWorkerExitStatus" in bridge
    assert "standardError = controlPipe.fileHandleForReading" in bridge
    assert "PLAYWRIGHT_BROWSERS_PATH" in bridge
    assert "allowedKinds" in bridge and '"approve"' in bridge and '"shutdown"' in bridge
    permissions = (mac_dir / "DeskAgent" / "Permissions.swift").read_text(encoding="utf-8")
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    assert pin.team_id in permissions
    assert pin.app_executable_sha256 in permissions
    assert pin.standalone_cli_sha256 in permissions
    assert pin.asset_sha256 in permissions
    assert "AXIsProcessTrustedWithOptions" in permissions
    assert "CGPreflightListenEventAccess" in permissions
    assert "CGRequestListenEventAccess" in permissions
    assert "cua-driver" in permissions and '"permissions", "grant"' in permissions
    window_probe = (mac_dir / "DeskAgent" / "WindowProbe.swift").read_text(encoding="utf-8")
    assert "frontmostApplication" in window_probe
    assert "kAXFocusedWindowAttribute" in window_probe
    assert "AXModal" in window_probe and "AXSheets" in window_probe
    assert "com.apple.SecurityAgent" in window_probe
    assert "com.apple.keychainaccess" in window_probe
    assert "backingScaleFactor" in window_probe
    assert "candidates.count == 1" in window_probe
    assert "axWindows:" not in window_probe or "CFEqual" not in window_probe
    assert "verifiedCuaProcessIdentities" in permissions
    assert "SecCodeCopyGuestWithAttributes" in permissions and "SecCodeCheckValidity" in permissions
    input_watch = (mac_dir / "DeskAgent" / "InputWatch.swift").read_text(encoding="utf-8")
    assert ".listenOnly" in input_watch
    assert "passUnretained(event)" in input_watch
    assert "tapDisabledByTimeout" in input_watch
    assert "approvalModeFenced" in input_watch and "Escape always stops" in input_watch
    approval = (mac_dir / "DeskAgent" / "Approval.swift").read_text(encoding="utf-8")
    assert "WKWebView" not in approval and "WebKit" not in approval
    assert "Return/Enter never confirms" in approval
    assert 'keyEquivalent = ""' in approval
    key_store = (mac_dir / "DeskAgent" / "KeyStore.swift").read_text(encoding="utf-8")
    assert "SecItemCopyMatching" in key_store and "releaseCredential" in key_store
    assert "print(" not in key_store
    app_swift = (mac_dir / "DeskAgent" / "App.swift").read_text(encoding="utf-8")
    assert "signalPriorityStop" in app_swift and "NSStatusBar.system.statusItem" in app_swift
    assert "Stop" in app_swift and "Update is always available" not in app_swift
    assert "--bridge-selftest" in app_swift and "--probe-selftest" in app_swift
    assert "#if DEBUG" in app_swift and "DESKAGENT_SELFTEST_PYTHON" in app_swift
    assert "external_overrides_disabled_in_release" in app_swift
    assert "desktopLaneBlockedReason" in app_swift
    assert "NOT Cua get_window_state" in app_swift and "verify_cua_window_state" in app_swift
    assert "verifiedCuaProcessIdentities" in app_swift and "setVerifiedAgentPIDs" in app_swift
    for plist_path, expected_id, expected_exe in (
        (mac_dir / "DeskAgent" / "Info.plist", "local.deskagent.host", "DeskAgent"),
        (mac_dir / "Fixture" / "Info.plist", "local.deskagent.fixture", "DeskAgentFixture"),
    ):
        plist = plistlib.loads(plist_path.read_bytes())
        assert plist["CFBundleIdentifier"] == expected_id
        assert plist["CFBundleExecutable"] == expected_exe
        assert plist["LSMinimumSystemVersion"] == "14.0"
    host_plist = plistlib.loads((mac_dir / "DeskAgent" / "Info.plist").read_bytes())
    assert host_plist["LSUIElement"] is True
    fixture_swift = (mac_dir / "Fixture" / "FixtureApp.swift").read_text(encoding="utf-8")
    for needle in (
        "NSSearchField",
        "NSSecureTextField",
        "CanvasView",
        "--config",
        "state_path",
        "ledger_path",
        "ready_file",
        "port_file",
        "session_secret",
        "FixtureHTTPServer",
        "desktop_observe",
        "desktop_select",
        "desktop_note",
        "focus_stolen",
        "scale_changed",
        "import SQLite3",
    ):
        assert needle in fixture_swift
    pbxproj = (mac_dir / "DeskAgent.xcodeproj" / "project.pbxproj").read_text(encoding="utf-8")
    for name in [*swift_files, "FixtureApp.swift"]:
        assert name in pbxproj
    for target in (
        "DeskAgent",
        "DeskAgentFixture",
        "local.deskagent.host",
        "local.deskagent.fixture",
    ):
        assert target in pbxproj
    assert "SWIFT_VERSION = 5.0;" in pbxproj and "SWIFT_VERSION = 5.9;" not in pbxproj
    assert 'OTHER_LDFLAGS = "-lsqlite3";' in pbxproj
    assert pbxproj.count("{") == pbxproj.count("}")
    import re

    ids = set(re.findall(r"\b[0-9A-F]{24}\b", pbxproj))
    assert len(ids) >= 30
    for scheme in ("DeskAgent", "Fixture"):
        scheme_path = (
            mac_dir / "DeskAgent.xcodeproj" / "xcshareddata" / "xcschemes" / f"{scheme}.xcscheme"
        )
        assert scheme_path.is_file()
        assert scheme in scheme_path.read_text(encoding="utf-8")


def test_packaging_scripts_fail_safely_off_mac_and_on_missing_prereqs() -> None:
    scripts = [
        "packaging/macos/build_app.sh",
        "packaging/macos/sign_app.sh",
        "packaging/macos/notarize.sh",
        "packaging/macos/build_dmg.sh",
        "packaging/macos/install.sh",
        "packaging/macos/uninstall.sh",
        "packaging/macos/verify_release.sh",
    ]
    for script in scripts:
        path = REPO_ROOT / script
        assert path.is_file()
        syntax = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
        assert syntax.returncode == 0, syntax.stderr
        if _is_darwin():
            continue
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
        }
        result = subprocess.run(
            ["bash", str(path)], cwd=REPO_ROOT, env=env, capture_output=True, text=True
        )
        assert result.returncode == 2, (script, result.stdout, result.stderr)
        assert "BLOCKED:" in result.stderr
    compile_check = subprocess.run(
        [
            sys.executable,
            "-c",
            "import ast, pathlib; ast.parse(pathlib.Path('packaging/macos/worker_entry.py').read_text())",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert compile_check.returncode == 0, compile_check.stderr
    install_text = (REPO_ROOT / "packaging/macos/INSTALL.txt").read_text(encoding="utf-8")
    for needle in ("Install", "Update", "Uninstall", "permissions", "Keychain", "Cua Driver"):
        assert needle in install_text
    assert (REPO_ROOT / "packaging/macos/licenses/CuaDriver-LICENSE.txt").is_file()
    assert (REPO_ROOT / "packaging/macos/licenses/CuaDriver-THIRD_PARTY_NOTICES.md").is_file()
    build_text = (REPO_ROOT / "packaging/macos/build_app.sh").read_text(encoding="utf-8")
    assert "chromium-1260" in build_text and "chromium_headless_shell-1260" in build_text
    assert (
        "Mach-O" in build_text and "lipo -archs" in build_text and "shebang" in build_text.lower()
    )
    assert "PLAYWRIGHT_BROWSERS_PATH" in (REPO_ROOT / "mac/DeskAgent/Bridge.swift").read_text(
        encoding="utf-8"
    )
    fixture_wrapper = REPO_ROOT / "mac/Fixture/run_fixture.sh"
    assert fixture_wrapper.is_file() and fixture_wrapper.stat().st_mode & 0o111
    runner = REPO_ROOT / "packaging/macos/live_acceptance.py"
    assert runner.is_file()
    ast_check = subprocess.run(
        [
            sys.executable,
            "-c",
            "import ast, pathlib; ast.parse(pathlib.Path('packaging/macos/live_acceptance.py').read_text())",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert ast_check.returncode == 0, ast_check.stderr


def test_packaging_scripts_are_guarded_and_worker_bootstrap_fails_safely(
    tmp_path: Path,
) -> None:
    scripts = [
        "packaging/macos/build_app.sh",
        "packaging/macos/sign_app.sh",
        "packaging/macos/notarize.sh",
        "packaging/macos/build_dmg.sh",
        "packaging/macos/install.sh",
        "packaging/macos/uninstall.sh",
        "packaging/macos/verify_release.sh",
    ]
    for script in scripts:
        path = REPO_ROOT / script
        text = path.read_text(encoding="utf-8")
        assert path.stat().st_mode & 0o111, script
        assert text.startswith("#!/usr/bin/env bash"), script
        assert "set -euo pipefail" in text, script
        assert "BLOCKED:" in text and "exit 2" in text, script
        assert "tccutil" not in text and "TCC.db" not in text, script
        assert "set -x" not in text, script
    install_text = (REPO_ROOT / "packaging/macos/install.sh").read_text(encoding="utf-8")
    uninstall_text = (REPO_ROOT / "packaging/macos/uninstall.sh").read_text(encoding="utf-8")
    assert "never edits tcc" in install_text.lower()
    assert "never edits tcc" in uninstall_text.lower()
    assert "Revoke permissions manually" in uninstall_text
    sign_text = (REPO_ROOT / "packaging/macos/sign_app.sh").read_text(encoding="utf-8")
    assert "--options runtime" in sign_text and "--timestamp" in sign_text
    assert "mapfile" not in sign_text and "readarray" not in sign_text
    assert "*.framework" in sign_text and "*.bundle" in sign_text and "nested bundles" in sign_text
    assert "security add-" not in sign_text and "find-generic-password" not in sign_text
    notarize_text = (REPO_ROOT / "packaging/macos/notarize.sh").read_text(encoding="utf-8")
    assert "[redacted]" in notarize_text and "--keychain-profile" in notarize_text
    assert 'echo "$password"' not in notarize_text

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "DESKAGENT_NONCE_FD": "99999",
    }
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "packaging/macos/worker_entry.py")],
        cwd=REPO_ROOT,
        env=env,
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "worker handshake failed: BridgeClosed" in result.stderr
    assert "Traceback" not in result.stderr and "sk-" not in result.stderr


# ---------------------------------------------------------------------------
# Gated real macOS 14+ arm64 release checks (explicit BLOCKED skips elsewhere)
# ---------------------------------------------------------------------------


def _is_darwin() -> bool:
    return os.uname().sysname == "Darwin"


def _require_macos_live() -> None:
    if not _is_darwin():
        pytest.skip(
            "BLOCKED: real Apple silicon macOS 14+ host is unavailable on this Linux machine"
        )
    if os.uname().machine != "arm64":
        pytest.skip("BLOCKED: Apple silicon arm64 hardware is required (Intel is out of scope)")
    if int(os.uname().release.split(".", 1)[0]) < 14:
        pytest.skip("BLOCKED: macOS 14 or newer is required")
    if os.environ.get("DESKAGENT_MAC_LIVE") != "1":
        pytest.skip(
            "BLOCKED: real logged-in sandbox macOS account, actual permissions and "
            "DESKAGENT_MAC_LIVE=1 are required"
        )


def test_real_mac_cua_driver_pin_signature_and_identity() -> None:
    _require_macos_live()
    if not Path("/Applications/CuaDriver.app").is_dir():
        pytest.skip("BLOCKED: signed /Applications/CuaDriver.app is not installed")
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    installation = verify_cua_installation(pin)
    assert installation.signature_valid is True
    assert installation.release_identity is True
    assert installation.team_id == CUA_TEAM_ID


def test_real_mac_fixture_launch_and_state_smoke() -> None:
    if not _is_darwin() or os.uname().machine != "arm64":
        pytest.skip("BLOCKED: AppKit fixture needs Apple silicon macOS 14+")
    cand = os.environ.get("DESKAGENT_MAC_FIXTURE_APP")
    candidates = [Path(cand)] if cand else []
    candidates.extend(
        REPO_ROOT / p
        for p in (
            "build/macos/DeskAgentFixture.app",
            "build/macos/products/DeskAgentFixture.app",
            "build/ci-fixture-derived/Build/Products/Debug/DeskAgentFixture.app",
            "build/ci-fixture-derived/Build/Products/Release/DeskAgentFixture.app",
            "mac/Fixture/DeskAgentFixture.app",
        )
    )
    fixture_app = next(
        (
            path
            for path in candidates
            if (path / "Contents" / "MacOS" / "DeskAgentFixture").is_file()
        ),
        None,
    )
    if fixture_app is None:
        pytest.skip(
            "BLOCKED: built DeskAgentFixture.app is unavailable; run "
            "xcodebuild -project mac/DeskAgent.xcodeproj -scheme Fixture first "
            "or set DESKAGENT_MAC_FIXTURE_APP"
        )
    executable = fixture_app / "Contents" / "MacOS" / "DeskAgentFixture"
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        state = root / "state.json"
        ledger = root / "ledger.sqlite3"
        port_file = root / "fixture.port"
        ready_file = root / "fixture.ready"
        secret = "fixture-smoke-secret"
        records = [
            {
                "id": 101,
                "label": "Record 101 — smoke",
                "detail": "d1",
                "status": "open",
                "amount": 120,
            }
        ]
        config = {
            "v": 1,
            "state_path": str(state),
            "ledger_path": str(ledger),
            "port_file": str(port_file),
            "ready_file": str(ready_file),
            "session_secret": secret,
            "records": records,
            "sibling_records": [],
            "fault": None,
            "target_id": 101,
        }
        config_path = root / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        proc = subprocess.Popen(
            [str(executable), "--config", str(config_path)],
            env={"HOME": temp, "TMPDIR": temp, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not state.is_file() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            if not state.is_file() or not ready_file.is_file():
                pytest.skip("BLOCKED: no logged-in WindowServer session for the AppKit fixture")
            payload = json.loads(state.read_text(encoding="utf-8"))
            assert payload["backend"] == "appkit"
            assert payload["v"] == 1
            main = next(w for w in payload["windows"] if w["id"] == "main")
            assert main["title"] == "Records — DeskAgent Fixture"
            assert main["visible_record_ids"] == [101]
            assert main["selected_record"] is None
            assert main["canvas_accessible"] is False
            assert payload["focused_window"] == "main"
            assert main["records"][0]["id"] == 101
        finally:
            proc.terminate()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=3)


def _live_runner() -> Path:
    return REPO_ROOT / "packaging/macos/live_acceptance.py"


def _run_live_runner(*steps: str) -> dict[str, Any]:
    env = dict(os.environ)
    env.setdefault("PYTHONPATH", f"{REPO_ROOT / 'src'}{os.pathsep}{REPO_ROOT}")
    command = [sys.executable, str(_live_runner())]
    for step in steps:
        command.extend(["--only", step])
    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    try:
        report: dict[str, Any] = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        report = {}
    if result.returncode == 2:
        detail = "; ".join(str(item) for item in report.get("blocked", []))
        if not detail:
            details = [
                f"{name}: {info.get('detail')}"
                for name, info in (report.get("steps") or {}).items()
                if isinstance(info, dict) and info.get("status") == "blocked"
            ]
            detail = "; ".join(details) or result.stdout.strip() or result.stderr.strip()
        pytest.skip(f"BLOCKED: live macOS acceptance prerequisites missing: {detail}")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    assert report.get("status") == "passed"
    return report


def test_real_mac_live_bundled_host_worker_nonce_and_stop_pipes() -> None:
    report = _run_live_runner("bridge")
    assert report["steps"]["bridge"]["status"] == "passed"


def test_real_mac_live_real_cua_window_read_and_fixture_mutation() -> None:
    report = _run_live_runner("cua-fixture")
    assert report["steps"]["cua-fixture"]["status"] == "passed"


def test_real_mac_live_retina_geometry_and_coordinate_click() -> None:
    report = _run_live_runner("retina")
    assert report["steps"]["retina"]["status"] == "passed"


def test_real_mac_live_focus_and_duplicate_window_ambiguity() -> None:
    report = _run_live_runner("focus")
    assert report["steps"]["focus"]["status"] == "passed"


def test_real_mac_live_cua_driver_pin_signature_and_identity() -> None:
    _require_macos_live()
    if not Path("/Applications/CuaDriver.app").is_dir():
        pytest.skip("BLOCKED: signed /Applications/CuaDriver.app is not installed")
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    installation = verify_cua_installation(pin)
    assert installation.signature_valid is True
    assert installation.release_identity is True
    assert installation.team_id == CUA_TEAM_ID


def _control_frame(frame_type: bytes, payload: bytes) -> bytes:
    return frame_type + len(payload).to_bytes(4, "big") + payload


def _worker_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DESKAGENT_HOST_IN_FD": "0",
        "DESKAGENT_HOST_OUT_FD": "1",
        "DESKAGENT_CONTROL_FD": "2",
    }


def _spawn_worker_entry(home: Path) -> tuple[subprocess.Popen[bytes], int, int, int]:
    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()
    control_r, control_w = os.pipe()
    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "packaging/macos/worker_entry.py")],
        stdin=stdin_r,
        stdout=stdout_w,
        stderr=control_r,
        env=_worker_env(home),
        close_fds=True,
    )
    os.close(stdin_r)
    os.close(stdout_w)
    os.close(control_r)
    return proc, stdin_w, stdout_r, control_w


def _read_one_line(fd: int, timeout: float = 2.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    data = bytearray()
    while time.monotonic() < deadline:
        remaining = max(0.0, deadline - time.monotonic())
        ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
        if not ready:
            continue
        chunk = os.read(fd, 1)
        if not chunk:
            return None
        data.extend(chunk)
        if chunk == b"\n":
            break
    if not data.endswith(b"\n"):
        return None
    parsed = json.loads(data.decode("utf-8"))
    return parsed if isinstance(parsed, dict) else None


def _json_line(message: Mapping[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n"


def _hello_response(nonce: bytes, *, wrong: bool = False) -> bytes:
    digest = hashlib.sha256(b"wrong" if wrong else nonce).hexdigest()
    return _json_line(
        {
            "v": 1,
            "id": "hello",
            "kind": "hello",
            "epoch": 0,
            "body": {
                "ok": True,
                "role": "host",
                "bundle_id": APP_BUNDLE_ID,
                "host_pid": os.getpid(),
                "nonce_sha256": digest,
                "protocol": 1,
            },
        }
    )


def _stop_worker(
    proc: subprocess.Popen[bytes],
    stdin_w: int,
    stdout_r: int,
    control_w: int,
) -> None:
    for fd in (stdin_w, stdout_r, control_w):
        with contextlib.suppress(OSError):
            os.close(fd)
    if proc.poll() is None:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=2.0)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2.0)


def test_worker_entry_coalesced_handshake_task_does_not_drop_callback_or_ack(
    tmp_path: Path,
) -> None:
    proc, stdin_w, stdout_r, control_w = _spawn_worker_entry(tmp_path)
    try:
        nonce = b"N" * 32
        os.write(control_w, _control_frame(b"N", nonce))
        hello = _read_one_line(stdout_r)
        assert hello is not None and hello["kind"] == "hello"
        assert hello["body"]["nonce_sha256"] == hashlib.sha256(nonce).hexdigest()
        task = _json_line(
            {
                "v": 1,
                "id": "task-1",
                "kind": "task",
                "epoch": 0,
                "body": {"action": "selftest"},
            }
        )
        # Coalesced single write: hello response immediately followed by task.
        os.write(stdin_w, _hello_response(nonce) + task)
        messages: list[dict[str, Any]] = []
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            line = _read_one_line(stdout_r, timeout=0.2)
            if line is not None:
                messages.append(line)
            event = [
                m
                for m in messages
                if m.get("kind") == "event"
                and isinstance(m.get("body"), dict)
                and m["body"].get("status") == "session_ready"
            ]
            acks = [m for m in messages if m.get("id") == "task-1" and m.get("kind") == "task"]
            if event and acks:
                break
        events = [
            m
            for m in messages
            if m.get("kind") == "event"
            and isinstance(m.get("body"), dict)
            and m["body"].get("status") == "session_ready"
        ]
        acks = [m for m in messages if m.get("id") == "task-1" and m.get("kind") == "task"]
        assert len(events) == 1, messages
        assert len(acks) == 1, messages
        assert acks[0]["body"]["ok"] is True and acks[0]["body"]["received"] is True
    finally:
        _stop_worker(proc, stdin_w, stdout_r, control_w)


def test_worker_entry_bad_handshake_fails_closed_without_event_or_ack(tmp_path: Path) -> None:
    proc, stdin_w, stdout_r, control_w = _spawn_worker_entry(tmp_path)
    try:
        nonce = b"B" * 32
        os.write(control_w, _control_frame(b"N", nonce))
        hello = _read_one_line(stdout_r)
        assert hello is not None and hello["kind"] == "hello"
        task = _json_line(
            {
                "v": 1,
                "id": "task-bad",
                "kind": "task",
                "epoch": 0,
                "body": {},
            }
        )
        os.write(stdin_w, _hello_response(nonce, wrong=True) + task)
        assert proc.wait(timeout=2.5) == 2
        remaining = bytearray()
        while True:
            ready, _, _ = select.select([stdout_r], [], [], 0.1)
            if not ready:
                break
            chunk = os.read(stdout_r, 4096)
            if not chunk:
                break
            remaining.extend(chunk)
        assert bytes(remaining) == b"", bytes(remaining)
    finally:
        _stop_worker(proc, stdin_w, stdout_r, control_w)


def test_control_frame_survives_a_timeout_in_the_middle() -> None:
    fds = [os.pipe() for _ in range(3)]
    bridge = MacHostBridge(read_fd=fds[0][0], write_fd=fds[1][1], control_fd=fds[2][0])
    try:
        frame = _control_frame(b"S", b"stop")
        for part in (frame[:3], frame[3:5], frame[5:7]):
            os.write(fds[2][1], part)
            with pytest.raises(BridgeTimeout):
                bridge._read_control_frame(0.05)
        os.write(fds[2][1], frame[7:] + _control_frame(b"I", b"next"))
        assert bridge._read_control_frame(1.0) == (ord("S"), b"stop")
        assert bridge._read_control_frame(1.0) == (ord("I"), b"next")
    finally:
        for fd in (fd for pair in fds for fd in pair):
            with contextlib.suppress(OSError):
                os.close(fd)


def test_stalled_worker_still_confirms_a_priority_stop(tmp_path: Path) -> None:
    proc, stdin_w, stdout_r, control_w = _spawn_worker_entry(tmp_path)
    try:
        nonce = b"Q" * 32
        os.write(control_w, _control_frame(b"N", nonce))
        hello = _read_one_line(stdout_r)
        assert hello is not None and hello["kind"] == "hello"
        os.write(stdin_w, _hello_response(nonce))
        time.sleep(0.2)
        # Longer than the heartbeat limit, so the worker also wants to stop by itself.
        proc.send_signal(signal.SIGSTOP)
        os.write(control_w, _control_frame(b"S", b"escape"))
        time.sleep(0.7)
        proc.send_signal(signal.SIGCONT)
        deadline = time.monotonic() + 3.0
        ack = None
        while ack is None and time.monotonic() < deadline:
            line = _read_one_line(stdout_r, timeout=0.1)
            if line is not None and line["body"].get("type") == "priority_stop_ack":
                ack = line["body"]["reason"]
        assert ack == "escape"
        assert proc.wait(timeout=2.0) == 0
    finally:
        _stop_worker(proc, stdin_w, stdout_r, control_w)


def test_worker_entry_priority_stop_control_frame_beats_heartbeat_timeout(
    tmp_path: Path,
) -> None:
    proc, stdin_w, stdout_r, control_w = _spawn_worker_entry(tmp_path)
    try:
        nonce = b"P" * 32
        os.write(control_w, _control_frame(b"N", nonce))
        hello = _read_one_line(stdout_r)
        assert hello is not None and hello["kind"] == "hello"
        os.write(stdin_w, _hello_response(nonce))
        started = time.monotonic()
        seq = 0
        while time.monotonic() - started < 0.7:
            seq += 1
            heartbeat = _json_line(
                {
                    "v": 1,
                    "id": f"hb-{seq}",
                    "kind": "heartbeat",
                    "epoch": 0,
                    "body": {
                        "seq": seq,
                        "tap_healthy": True,
                        "tap_enabled": True,
                        "listen_access": True,
                        "session_unlocked": True,
                    },
                }
            )
            os.write(stdin_w, heartbeat)
            time.sleep(0.1)
        assert proc.poll() is None, "worker must stay alive while heartbeats arrive"
        stop_started = time.monotonic()
        os.write(control_w, _control_frame(b"S", b"escape"))
        ack: dict[str, Any] | None = None
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            line = _read_one_line(stdout_r, timeout=0.1)
            if line is None:
                continue
            if (
                line.get("kind") == "event"
                and isinstance(line.get("body"), dict)
                and line["body"].get("type") == "priority_stop_ack"
            ):
                ack = line
                break
        assert ack is not None
        assert ack["body"]["reason"] == "escape"
        assert proc.wait(timeout=1.5) == 0
        assert time.monotonic() - stop_started < 0.8
    finally:
        _stop_worker(proc, stdin_w, stdout_r, control_w)


def test_live_acceptance_runner_reports_blocked_without_opt_in() -> None:
    env = dict(os.environ)
    env.pop("DESKAGENT_MAC_LIVE", None)
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "packaging/macos/live_acceptance.py")],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 2
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report["status"] == "blocked"
    assert report["blocked"]
    assert report.get("steps") == {}


def test_fixture_app_implements_shared_ticket02_control_boundary() -> None:
    fixture_swift = (REPO_ROOT / "mac/Fixture/FixtureApp.swift").read_text(encoding="utf-8")
    for action in (
        "observe",
        "focus_window",
        "search",
        "dismiss_modal",
        "ack_cancel",
        "click_canvas",
        "select",
        "set_note",
        "press_switch",
        "trigger_modal",
    ):
        assert f'case "{action}"' in fixture_swift
    for event_kind in (
        "desktop_observe",
        "desktop_focus",
        "desktop_search",
        "desktop_select",
        "desktop_note",
        "desktop_switch",
        "blocked_attempt",
        "modal_dismissed",
        "cancel_acknowledged",
        "focus_stolen",
        "scale_changed",
    ):
        assert event_kind in fixture_swift
    assert "Test switch" in fixture_swift
    assert "test_switch_on" in fixture_swift
    assert "test_switch_press_count" in fixture_swift
    assert "lost_reply" in fixture_swift
    assert "delayed_modal" in fixture_swift
    assert '"port_file"' in fixture_swift and "ready_file" in fixture_swift
    assert '"/state"' in fixture_swift and '"/command"' in fixture_swift
    assert "X-Session" in fixture_swift or 'headers["x-session"]' in fixture_swift
    assert "local.deskagent.fixture" in (REPO_ROOT / "mac/Fixture/Info.plist").read_text(
        encoding="utf-8"
    )
    wrapper = (REPO_ROOT / "mac/Fixture/run_fixture.sh").read_text(encoding="utf-8")
    assert "DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture" in wrapper
    assert "--config" not in wrapper or 'exec "$candidate" "$@"' in wrapper


def test_open_workspace_uses_hardened_wrapper_on_darwin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from deskagent.drivers.tools.workspace import open_workspace

    root = tmp_path / "ws"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    (root / "drafts").mkdir(mode=0o700)
    os.chmod(root / "drafts", 0o700)
    descriptor = WorkspaceDescriptor(id="ws-mac", root=root)
    monkeypatch.setattr(
        os,
        "uname",
        lambda: SimpleNamespace(
            sysname="Darwin", machine="arm64", release="23.0", version="", nodename=""
        ),
    )
    monkeypatch.setattr(
        macos_module,
        "darwin_volume_metadata",
        lambda _path: {
            "volume_id": "VOL-TEST",
            "apfs": True,
            "case_sensitive": False,
            "unicode_normalization_insensitive": True,
            "alias_detection": True,
        },
    )
    workspace = open_workspace(descriptor)
    try:
        assert isinstance(cast(Any, workspace), HardenedWorkspace)
        draft = workspace.create_draft("drafts/mac.txt", "hello")
        assert draft.created is True
    finally:
        workspace.close()
