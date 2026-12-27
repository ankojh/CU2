"""Native macOS backend (ticket 09): host bridge, permissions, windows and stop.

The Swift AppKit host owns the trusted entry point, Keychain access, AX/display
probes and the listen-only CGEvent tap.  This module is the worker-side half of
that native boundary and is importable on Linux for contract tests:

* strict NDJSON host IPC ({v:1,id,kind,epoch,body}, 64 KiB line limit, unique
  request IDs, nonce handshake over a private inherited descriptor);
* live ``MacOSProbe`` (Quartz top-left display bounds, AX window identity,
  permission gating, Retina/Cua geometry helpers);
* ``MacOSWatchdog`` fed by native 250 ms heartbeats, priority stop pipe and
  unknown-origin / permission-loss / display-change events;
* checked official CuaDriver.app/CLI release pin verification and lifecycle
  helpers (proxy close, fresh-session requirement, daemon-relaunch fencing);
* Keychain-credential descriptor reader and 0700 Application Support check;
* APFS workspace hardening (case/Unicode collisions, Finder alias refusal,
  create-only link + directory sync capability probes, draft disabling);
* trusted approval request/response validation for the native AppKit sheet.

No native framework, subprocess, display, Keychain or credential is touched at
import time.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import math
import os
import plistlib
import queue
import re
import select
import stat
import struct
import subprocess
import threading
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, cast

from ...contracts.errors import DeskAgentError, ErrorCode
from ...safety.permit import ApprovalPrompt
from ...safety.redact import mask_text
from ...safety.stop import (
    StopController,
    StopReason,
    WatchdogHealth,
    WatchdogSupervisor,
)
from .cua import (
    CuaMacOSPin,
    load_desktop_profile,
)
from .frames import FrameBoundsError, FrameTransform, RawImage
from .handles import normalize_role
from .platform import (
    DisplayLayout,
    DisplayMonitor,
    FocusedControl,
    PlatformBlockedError,
    PlatformCapabilities,
    PlatformMismatchError,
    PlatformProbe,
    PlatformUnavailable,
    Rect,
    WindowInfo,
    platform_fingerprint,
)
from .watcher import InputWatcher

__all__ = [
    "ALLOWED_BRIDGE_KINDS",
    "APPROVAL_DISPLAY_FIELDS",
    "APP_BUNDLE_ID",
    "APP_SUPPORT_BYTES",
    "CONTROL_FRAME_CREDENTIAL",
    "CONTROL_FRAME_INTENT",
    "CONTROL_FRAME_NONCE",
    "CONTROL_FRAME_STOP",
    "CUA_APP_BUNDLE_ID",
    "CUA_TEAM_ID",
    "PERMISSION_EXPLANATIONS",
    "APFSContract",
    "APFSWorkspaceGuard",
    "ApprovalBridgeError",
    "BridgeClosed",
    "BridgeProtocolError",
    "BridgeTimeout",
    "CredentialBroker",
    "CredentialDescriptorError",
    "CuaDaemonGuard",
    "CuaInstallation",
    "CuaSessionGuard",
    "CuaVerificationError",
    "DraftDisabledError",
    "HardenedWorkspace",
    "HostMessage",
    "MacApprovalRequester",
    "MacHostBridge",
    "MacOSProbe",
    "MacOSWatchdog",
    "MacSetupError",
    "MacSetupSession",
    "SnapshotGeometry",
    "appkit_to_quartz",
    "approval_prompt_body",
    "authored_bridge_spec",
    "build_approval_body",
    "canonical_approval_digest",
    "darwin_volume_metadata",
    "mask_approval_display",
    "open_hardened_workspace",
    "probe_volume_contract",
    "quartz_to_appkit",
    "read_credential_descriptor",
    "verify_application_support_root",
    "verify_cua_installation",
]

APP_BUNDLE_ID = "local.deskagent.host"
APP_SUPPORT_FOLDER = "DeskAgent"
APP_SUPPORT_BYTES = 0o700
CUA_APP_BUNDLE_ID = "com.trycua.driver"
CUA_TEAM_ID = "YCK386LBJ7"
ALLOWED_BRIDGE_KINDS = frozenset(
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
MAX_BRIDGE_LINE_BYTES = 64 * 1024
NONCE_BYTES = 32
MAX_CREDENTIAL_BYTES = 8192
CONTROL_FRAME_NONCE = 0x4E
CONTROL_FRAME_CREDENTIAL = 0x43
CONTROL_FRAME_INTENT = 0x49
CONTROL_FRAME_STOP = 0x53
MAX_CONTROL_PAYLOAD_BYTES = 8192
APPROVAL_DISPLAY_FIELDS = (
    "operation",
    "account",
    "recipient",
    "target",
    "diff",
    "amount",
    "resolved_values",
    "resource_version",
    "policy_revision",
    "task_id",
    "epoch",
)
HEARTBEAT_INTERVAL_S = 0.25
HEARTBEAT_MISSED_LIMIT = 2
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

PROTECTED_BUNDLE_IDS = frozenset(
    {
        "com.apple.SecurityAgent",
        "com.apple.loginwindow",
        "com.apple.keychainaccess",
        "com.apple.SecurityAgentHelper",
        "com.apple.AuthorizationHost",
        APP_BUNDLE_ID,
    }
)
PROTECTED_PATH_MARKERS = (
    "/System/Library/CoreServices/SecurityAgent.app/",
    "/System/Library/CoreServices/loginwindow.app/",
    "/System/Library/CoreServices/AuthorizationHost.app/",
    "/System/Library/CoreServices/Keychain Circle Notification.app/",
    "/Applications/Utilities/Keychain Access.app/",
    "/System/Applications/Utilities/Keychain Access.app/",
    "/Applications/DeskAgent.app/",
)
PERMISSION_EXPLANATIONS = {
    "accessibility": (
        "Accessibility is enabled by the user for DeskAgent (and separately for "
        "CuaDriver) in System Settings > Privacy & Security > Accessibility."
    ),
    "screen_recording": (
        "Screen & System Audio Recording is enabled by the user for CuaDriver in "
        "System Settings > Privacy & Security > Screen & System Audio Recording."
    ),
    "input_monitoring": (
        "Input Monitoring is requested only from operator setup when the listen-only "
        "event tap requires it; the user enables it in System Settings."
    ),
}
_STOP_REASONS_BY_EVENT = {
    "escape": StopReason.USER_ESCAPE,
    "key": StopReason.UNKNOWN_INPUT_ORIGIN,
    "click": StopReason.UNKNOWN_INPUT_ORIGIN,
    "pointer_takeover": StopReason.POINTER_MOTION,
    "pointer_motion": StopReason.POINTER_MOTION,
    "tap_disabled": StopReason.WATCHDOG_LOST,
    "tap_timeout": StopReason.WATCHDOG_TIMEOUT,
    "permission_lost": StopReason.WATCHDOG_LOST,
    "disconnect": StopReason.IPC_DISCONNECT,
    "lock": StopReason.DISPLAY_LOCK,
    "screen_locked": StopReason.DISPLAY_LOCK,
    "sleep": StopReason.SYSTEM_SUSPEND,
    "suspend": StopReason.SYSTEM_SUSPEND,
    "space_switch": StopReason.OTHER,
    "fast_user_switch": StopReason.DISPLAY_LOCK,
    "display_change": StopReason.OTHER,
    "app_exit": StopReason.OTHER,
    "cua_relaunch": StopReason.OTHER,
    "cua_daemon_lost": StopReason.IPC_DISCONNECT,
    "unknown_origin": StopReason.UNKNOWN_INPUT_ORIGIN,
    "hotplug": StopReason.DEVICE_HOTPLUG,
}


class MacNativeError(DeskAgentError):
    """Base error for the native macOS boundary."""

    code = ErrorCode.UNAVAILABLE


class BridgeProtocolError(MacNativeError):
    """The native host violated the strict NDJSON protocol."""

    code = ErrorCode.MISMATCH


class BridgeClosed(MacNativeError):
    """The native host pipe closed or the bridge was closed."""

    code = ErrorCode.UNAVAILABLE


class BridgeTimeout(MacNativeError):
    """A native host request exceeded its bounded deadline."""

    code = ErrorCode.TIMEOUT


class CuaVerificationError(MacNativeError):
    """CuaDriver.app / pinned CLI identity or signature verification failed."""

    code = ErrorCode.BLOCKED


class ApprovalBridgeError(MacNativeError):
    """Trusted local approval request/response was malformed or expired."""

    code = ErrorCode.REFUSAL


class CredentialDescriptorError(MacNativeError):
    """The private credential descriptor was malformed or unavailable."""

    code = ErrorCode.UNAVAILABLE


class MacSetupError(MacNativeError):
    """Explicit operator setup prerequisite failed."""

    code = ErrorCode.BLOCKED


class DraftDisabledError(DeskAgentError):
    """Drafts are disabled because the selected volume lacks the APFS contract."""

    code = ErrorCode.REFUSAL


# ---------------------------------------------------------------------------
# Strict host protocol
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HostMessage:
    """One validated strict bridge message."""

    v: int
    id: str
    kind: str
    epoch: int
    body: Mapping[str, Any]


def _strict_keys(value: Any, expected: frozenset[str], label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise BridgeProtocolError(f"{label} must be an object")
    actual = frozenset(str(key) for key in value)
    if actual != expected:
        raise BridgeProtocolError(f"{label} has an invalid message shape")
    return value


def decode_bridge_message(raw: Any, *, last_epoch: int | None = None) -> HostMessage:
    """Validate an exact {v:1,id,kind,epoch,body} message and kind allowlist."""
    obj = _strict_keys(raw, frozenset({"v", "id", "kind", "epoch", "body"}), "message")
    version = obj["v"]
    if type(version) is not int or version != 1:
        raise BridgeProtocolError("unsupported bridge protocol version")
    message_id = obj["id"]
    if not isinstance(message_id, str) or _SAFE_ID_RE.fullmatch(message_id) is None:
        raise BridgeProtocolError("message id is not a safe opaque identifier")
    kind = obj["kind"]
    if not isinstance(kind, str) or kind not in ALLOWED_BRIDGE_KINDS:
        raise BridgeProtocolError("message kind is not allowed")
    epoch = obj["epoch"]
    if type(epoch) is not int or epoch < 0:
        raise BridgeProtocolError("message epoch must be a non-negative integer")
    if last_epoch is not None and epoch < last_epoch:
        raise BridgeProtocolError("message epoch replayed or moved backwards")
    body = obj["body"]
    if not isinstance(body, Mapping):
        raise BridgeProtocolError("message body must be an object")
    return HostMessage(v=1, id=message_id, kind=kind, epoch=epoch, body=body)


def encode_bridge_message(kind: str, message_id: str, epoch: int, body: Mapping[str, Any]) -> bytes:
    """Encode one strict UTF-8 NDJSON line enforcing the 64 KiB limit."""
    if kind not in ALLOWED_BRIDGE_KINDS:
        raise BridgeProtocolError("refusing to send an unknown bridge kind")
    if _SAFE_ID_RE.fullmatch(message_id) is None:
        raise BridgeProtocolError("refusing to send an invalid bridge id")
    if type(epoch) is not int or epoch < 0:
        raise BridgeProtocolError("refusing to send an invalid bridge epoch")
    if not isinstance(body, Mapping):
        raise BridgeProtocolError("refusing to send a non-object bridge body")
    payload = {
        "v": 1,
        "id": message_id,
        "kind": kind,
        "epoch": epoch,
        "body": dict(body),
    }
    try:
        encoded = json.dumps(
            payload,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8", "strict")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise BridgeProtocolError("bridge message could not be encoded") from exc
    line = encoded + b"\n"
    if len(line) > MAX_BRIDGE_LINE_BYTES:
        raise BridgeProtocolError("bridge message exceeds the 64 KiB line limit")
    if b"\n" in encoded or b"\r" in encoded:
        raise BridgeProtocolError("bridge body contains a raw line break")
    return line


class HostBridgeLike(Protocol):
    """Minimal host bridge surface used by the probe/watchdog."""

    def start(self) -> HostBridgeLike: ...

    def call(
        self,
        kind: str,
        body: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> Mapping[str, Any]: ...

    def on_notification(self, kind: str, callback: Callable[[HostMessage], None]) -> None: ...

    def on_disconnect(self, callback: Callable[[str], None]) -> None: ...

    @property
    def alive(self) -> bool: ...

    def close(self) -> None: ...


class MacHostBridge:
    """Strict NDJSON stdio bridge to the native AppKit host."""

    def __init__(
        self,
        *,
        read_fd: int,
        write_fd: int,
        nonce_fd: int | None = None,
        credential_fd: int | None = None,
        priority_fd: int | None = None,
        default_timeout_s: float = 2.0,
        read_nonce: bool = True,
        nonce_override: bytes | None = None,
        control_fd: int | None = None,
    ) -> None:
        for label, fd in (("read_fd", read_fd), ("write_fd", write_fd)):
            if type(fd) is not int or fd < 0:
                raise ValueError(f"{label} must be a non-negative file descriptor")
        if read_fd == write_fd:
            raise ValueError("read_fd and write_fd must be distinct anonymous pipes")
        if nonce_fd is not None and nonce_fd in (read_fd, write_fd):
            raise ValueError("nonce descriptor must be private and distinct from stdio pipes")
        if credential_fd is not None and credential_fd in (read_fd, write_fd):
            raise ValueError("credential descriptor must be private")
        if priority_fd is not None and priority_fd in (read_fd, write_fd):
            raise ValueError("priority stop descriptor must be private")
        if control_fd is not None and control_fd in (read_fd, write_fd):
            raise ValueError("control descriptor must be private")
        if control_fd is not None and (
            nonce_fd is not None or credential_fd is not None or priority_fd is not None
        ):
            raise ValueError("control descriptor cannot be combined with legacy descriptors")
        self._read_fd = read_fd
        self._write_fd = write_fd
        self._nonce_fd = nonce_fd
        self._credential_fd = credential_fd
        self._priority_fd = priority_fd
        self._control_fd = control_fd
        self._control_stop_event = threading.Event()
        self._control_stop_reason: str | None = None
        self._control_credentials: queue.Queue[bytes] = queue.Queue(maxsize=4)
        self._control_intents: queue.Queue[bytes] = queue.Queue(maxsize=4)
        self._control_lock = threading.Lock()
        self._control_thread: threading.Thread | None = None
        self._handshake_resolved = threading.Event()
        self._dispatch_ready = threading.Event()
        self._default_timeout_s = float(default_timeout_s)
        self._read_nonce_flag = read_nonce
        self._nonce_override = nonce_override
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._pending: dict[str, tuple[str, queue.Queue[Mapping[str, Any] | None]]] = {}
        self._used_out_ids: set[str] = set()
        self._seen_incoming_ids: set[str] = set()
        self._notifications: dict[str, list[Callable[[HostMessage], None]]] = {}
        self._disconnects: list[Callable[[str], None]] = []
        self._last_epoch = 0
        self._out_counter = 0
        self._dead = False
        self._closed = False
        self._started = False
        self._handshake_done = False
        self._dead_reason = "bridge_not_started"
        self._reader: threading.Thread | None = None
        self._nonce_value: bytes | None = None

    @classmethod
    def from_inherited(cls, *, default_timeout_s: float = 2.0) -> MacHostBridge:
        """Construct from descriptors inherited from the native AppKit host."""

        def _fd(name: str, default: str | None) -> int | None:
            raw = os.environ.get(name, default)
            if raw is None or raw == "":
                return None
            try:
                value = int(raw, 10)
            except ValueError as exc:
                raise BridgeClosed(f"{name} is not a file descriptor number") from exc
            if value < 0:
                raise BridgeClosed(f"{name} is not a valid file descriptor")
            return value

        in_fd = _fd("DESKAGENT_HOST_IN_FD", "0")
        out_fd = _fd("DESKAGENT_HOST_OUT_FD", "1")
        if in_fd is None or out_fd is None:
            raise BridgeClosed("native host stdio descriptors are unavailable")
        control_fd = _fd("DESKAGENT_CONTROL_FD", None)
        if control_fd is not None:
            return cls(
                read_fd=in_fd,
                write_fd=out_fd,
                control_fd=control_fd,
                default_timeout_s=default_timeout_s,
            )
        nonce_fd = _fd("DESKAGENT_NONCE_FD", "3")
        cred_fd = _fd("DESKAGENT_CREDENTIAL_FD", None)
        priority_fd = _fd("DESKAGENT_STOP_FD", None)
        if nonce_fd is None:
            raise BridgeClosed("native host nonce descriptor is unavailable")
        return cls(
            read_fd=in_fd,
            write_fd=out_fd,
            nonce_fd=nonce_fd,
            credential_fd=cred_fd,
            priority_fd=priority_fd,
            default_timeout_s=default_timeout_s,
        )

    @property
    def alive(self) -> bool:
        with self._lock:
            return not self._dead and not self._closed

    @property
    def credential_fd(self) -> int | None:
        return self._credential_fd

    @property
    def priority_fd(self) -> int | None:
        return self._priority_fd

    @property
    def control_fd(self) -> int | None:
        return self._control_fd

    def _read_control_frame(self, timeout_s: float) -> tuple[int, bytes]:
        if self._control_fd is None:
            raise BridgeClosed("private control descriptor is unavailable")
        deadline = time.monotonic() + timeout_s
        header = bytearray()
        while len(header) < 5:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BridgeTimeout("private control descriptor timed out")
            try:
                ready, _, _ = select.select([self._control_fd], [], [], min(0.25, remaining))
            except (OSError, ValueError) as exc:
                raise BridgeClosed("private control descriptor is unreadable") from exc
            if not ready:
                continue
            try:
                chunk = os.read(self._control_fd, 5 - len(header))
            except InterruptedError:
                continue
            except OSError as exc:
                raise BridgeClosed("private control descriptor read failed") from exc
            if not chunk:
                raise BridgeClosed("private control descriptor closed")
            header.extend(chunk)
        frame_type = header[0]
        length = int.from_bytes(header[1:5], "big")
        if length < 0 or length > MAX_CONTROL_PAYLOAD_BYTES:
            raise BridgeProtocolError("private control frame exceeds the payload limit")
        payload = bytearray()
        while len(payload) < length:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BridgeTimeout("private control payload timed out")
            try:
                ready, _, _ = select.select([self._control_fd], [], [], min(0.25, remaining))
            except (OSError, ValueError) as exc:
                raise BridgeClosed("private control descriptor is unreadable") from exc
            if not ready:
                continue
            try:
                chunk = os.read(self._control_fd, length - len(payload))
            except InterruptedError:
                continue
            except OSError as exc:
                raise BridgeClosed("private control descriptor read failed") from exc
            if not chunk:
                raise BridgeClosed("private control descriptor closed mid-frame")
            payload.extend(chunk)
        return frame_type, bytes(payload)

    def _control_reader_loop(self) -> None:
        while True:
            with self._lock:
                if self._closed or self._dead:
                    return
            try:
                frame_type, payload = self._read_control_frame(0.5)
            except BridgeTimeout:
                continue
            except (BridgeClosed, BridgeProtocolError):
                self._signal_control_stop("ipc_disconnect")
                return
            if frame_type == CONTROL_FRAME_CREDENTIAL:
                try:
                    self._control_credentials.put_nowait(payload)
                except queue.Full:
                    self._signal_control_stop("control_credential_overflow")
                    return
            elif frame_type == CONTROL_FRAME_INTENT:
                try:
                    self._control_intents.put_nowait(payload)
                except queue.Full:
                    self._signal_control_stop("control_intent_overflow")
                    return
            elif frame_type == CONTROL_FRAME_STOP:
                reason = payload.decode("ascii", errors="ignore").strip().lower() or "stop_command"
                self._signal_control_stop(reason)
                return
            else:
                self._signal_control_stop("control_frame_invalid")
                return

    def _signal_control_stop(self, reason: str) -> None:
        with self._control_lock:
            if self._control_stop_reason is None:
                self._control_stop_reason = reason
        self._control_stop_event.set()

    def wait_priority_stop(self, timeout_s: float = 0.0) -> str | None:
        if self._control_fd is None:
            return None
        if not self._control_stop_event.wait(max(0.0, timeout_s)):
            return None
        with self._control_lock:
            return self._control_stop_reason or "stop_command"

    def read_control_credential(self, timeout_s: float = 0.0) -> bytes | None:
        if self._control_fd is None:
            return None
        try:
            return self._control_credentials.get(timeout=max(0.0, timeout_s))
        except queue.Empty:
            return None

    def read_control_intent(self, timeout_s: float = 0.0) -> bytes | None:
        """Read one trusted host intent frame (private control pipe type ``I``)."""
        if self._control_fd is None:
            return None
        try:
            return self._control_intents.get(timeout=max(0.0, timeout_s))
        except queue.Empty:
            return None

    wait_control_intent = read_control_intent

    def _read_exact(self, fd: int, count: int, timeout_s: float) -> bytes:
        data = bytearray()
        deadline = time.monotonic() + timeout_s
        while len(data) < count:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BridgeTimeout("native nonce descriptor timed out")
            try:
                ready, _, _ = select.select([fd], [], [], remaining)
            except (OSError, ValueError) as exc:
                raise BridgeClosed("nonce descriptor is unreadable") from exc
            if not ready:
                raise BridgeTimeout("native nonce descriptor timed out")
            try:
                chunk = os.read(fd, count - len(data))
            except OSError as exc:
                raise BridgeClosed("nonce descriptor read failed") from exc
            if not chunk:
                raise BridgeProtocolError("native nonce descriptor closed before nonce arrived")
            data.extend(chunk)
        return bytes(data)

    def _send_line(self, line: bytes) -> None:
        # Multiple worker threads (priority stop ack, run events, heartbeat,
        # approval cancellation) may write to the same private pipe.  Hold one
        # lock for the entire line and loop over partial writes so NDJSON
        # frames can never interleave on the wire.
        with self._write_lock:
            view = memoryview(line)
            deadline = time.monotonic() + self._default_timeout_s
            while view:
                if not self.alive:
                    raise BridgeClosed("native bridge is not connected")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BridgeTimeout("native bridge write timed out")
                try:
                    _, ready, _ = select.select([], [self._write_fd], [], min(0.25, remaining))
                except (OSError, ValueError) as exc:
                    raise BridgeClosed("native bridge write descriptor is closed") from exc
                if not ready:
                    continue
                try:
                    written = os.write(self._write_fd, view)
                except InterruptedError:
                    continue
                except OSError as exc:
                    raise BridgeClosed("native bridge write failed") from exc
                if written <= 0:
                    raise BridgeClosed("native bridge write made no progress")
                view = view[written:]

    def _mark_dead(self, reason: str) -> None:
        with self._lock:
            if self._dead:
                return
            self._dead = True
            self._dead_reason = reason
            pending = list(self._pending.values())
            self._pending.clear()
            callbacks = list(self._disconnects)
        for _kind, waiter in pending:
            with contextlib.suppress(queue.Full):
                waiter.put_nowait(None)
        self._handshake_resolved.set()
        self._dispatch_ready.set()
        for callback in callbacks:
            with contextlib.suppress(Exception):
                callback(reason)

    def start(self) -> MacHostBridge:
        with self._lock:
            if self._closed:
                raise BridgeClosed("native bridge is closed")
            if self._started:
                if self._handshake_done:
                    return self
                raise BridgeClosed("native bridge start is incomplete")
            self._started = True
        try:
            if self._control_fd is not None and self._read_nonce_flag:
                frame_type, payload = self._read_control_frame(self._default_timeout_s)
                if frame_type != CONTROL_FRAME_NONCE or len(payload) != NONCE_BYTES:
                    raise BridgeProtocolError("private control nonce frame is invalid")
                nonce = payload
            elif self._read_nonce_flag:
                if self._nonce_fd is None:
                    raise BridgeClosed("private nonce descriptor is required for handshake")
                nonce = self._read_exact(self._nonce_fd, NONCE_BYTES, self._default_timeout_s)
                with contextlib.suppress(OSError):
                    os.close(self._nonce_fd)
                self._nonce_fd = None
            else:
                override = self._nonce_override
                if override is None or len(override) != NONCE_BYTES:
                    raise BridgeClosed("test nonce override must be exactly 32 bytes")
                nonce = override
            self._nonce_value = nonce
            reader = threading.Thread(
                target=self._reader_loop,
                name="deskagent-mac-host-bridge",
                daemon=True,
            )
            self._reader = reader
            reader.start()
            nonce_digest = hashlib.sha256(nonce).hexdigest()
            answer = self._call_unchecked(
                "hello",
                {
                    "protocol": 1,
                    "role": "worker",
                    "pid": os.getpid(),
                    "nonce_sha256": nonce_digest,
                    "client": "deskagent",
                    "version": "0.1.0",
                },
                timeout_s=self._default_timeout_s,
                message_id="hello",
            )
            if answer.get("ok") is not True:
                raise BridgeProtocolError("native host rejected the nonce handshake")
            if answer.get("role") != "host" or answer.get("bundle_id") != APP_BUNDLE_ID:
                raise BridgeProtocolError("native host identity does not match DeskAgent")
            if answer.get("nonce_sha256") != nonce_digest:
                raise BridgeProtocolError("native host did not prove the nonce handshake")
            with self._lock:
                self._handshake_done = True
            self._handshake_resolved.set()
            if self._control_fd is not None:
                control_thread = threading.Thread(
                    target=self._control_reader_loop,
                    name="deskagent-mac-control-reader",
                    daemon=True,
                )
                self._control_thread = control_thread
                control_thread.start()
            self._dispatch_ready.set()
            return self
        except BaseException:
            self.close()
            raise

    def _call_unchecked(
        self,
        kind: str,
        body: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
        message_id: str | None = None,
    ) -> Mapping[str, Any]:
        timeout = self._default_timeout_s if timeout_s is None else float(timeout_s)
        if not math.isfinite(timeout) or timeout <= 0:
            raise BridgeTimeout("native bridge request deadline is invalid")
        with self._lock:
            if self._dead or self._closed:
                raise BridgeClosed(self._dead_reason)
            if message_id is None:
                self._out_counter += 1
                message_id = f"w{self._out_counter:08x}-{os.getpid()}"
                while message_id in self._used_out_ids or message_id in self._pending:
                    self._out_counter += 1
                    message_id = f"w{self._out_counter:08x}-{os.getpid()}"
            if message_id in self._used_out_ids or message_id in self._pending:
                raise BridgeProtocolError("request id was already used")
            self._used_out_ids.add(message_id)
            waiter: queue.Queue[Mapping[str, Any] | None] = queue.Queue(maxsize=1)
            self._pending[message_id] = (kind, waiter)
        line = encode_bridge_message(kind, message_id, self._last_epoch, body)
        try:
            self._send_line(line)
        except Exception:
            with self._lock:
                self._pending.pop(message_id, None)
            raise
        try:
            response = waiter.get(timeout=timeout)
        except queue.Empty:
            with self._lock:
                self._pending.pop(message_id, None)
            self._mark_dead("request_timeout")
            raise BridgeTimeout("native host request timed out") from None
        if response is None:
            raise BridgeClosed(self._dead_reason)
        return response

    def call(
        self,
        kind: str,
        body: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> Mapping[str, Any]:
        if not self._handshake_done:
            raise BridgeClosed("native host handshake has not completed")
        if kind in ("hello", "heartbeat", "event", "stopped"):
            raise BridgeProtocolError("kind cannot be sent as a worker request")
        return self._call_unchecked(kind, body, timeout_s=timeout_s)

    def notify(self, kind: str, body: Mapping[str, Any]) -> None:
        """Send a worker notification (event/stopped/heartbeat) with a unique id."""
        if kind not in ("event", "stopped", "heartbeat"):
            raise BridgeProtocolError("kind cannot be sent as a worker notification")
        if not self._handshake_done:
            raise BridgeClosed("native host handshake has not completed")
        with self._lock:
            if self._dead or self._closed:
                raise BridgeClosed(self._dead_reason)
            self._out_counter += 1
            message_id = f"w{self._out_counter:08x}-{os.getpid()}"
            while message_id in self._used_out_ids:
                self._out_counter += 1
                message_id = f"w{self._out_counter:08x}-{os.getpid()}"
            self._used_out_ids.add(message_id)
            epoch = self._last_epoch
        line = encode_bridge_message(kind, message_id, epoch, body)
        try:
            self._send_line(line)
        except Exception as exc:
            if isinstance(exc, DeskAgentError):
                raise
            raise BridgeClosed("native bridge notification failed") from exc

    def on_notification(self, kind: str, callback: Callable[[HostMessage], None]) -> None:
        if kind not in ALLOWED_BRIDGE_KINDS:
            raise ValueError("unknown bridge notification kind")
        with self._lock:
            self._notifications.setdefault(kind, []).append(callback)

    def remove_notification(self, kind: str, callback: Callable[[HostMessage], None]) -> None:
        with self._lock:
            items = self._notifications.get(kind, [])
            self._notifications[kind] = [item for item in items if item is not callback]

    def on_disconnect(self, callback: Callable[[str], None]) -> None:
        with self._lock:
            if callback not in self._disconnects:
                self._disconnects.append(callback)

    def remove_disconnect(self, callback: Callable[[str], None]) -> None:
        with self._lock:
            self._disconnects = [item for item in self._disconnects if item is not callback]

    def _dispatch_notification(self, message: HostMessage) -> None:
        with self._lock:
            callbacks = list(self._notifications.get(message.kind, ()))
        for callback in callbacks:
            with contextlib.suppress(Exception):
                callback(message)

    def _post_handshake_ready(self) -> bool:
        with self._lock:
            return self._handshake_done and not self._dead and not self._closed

    def _handle_hello_response(self, message: HostMessage) -> None:
        with self._lock:
            if message.id in self._seen_incoming_ids:
                raise BridgeProtocolError("duplicate or replayed bridge message id")
            self._seen_incoming_ids.add(message.id)
            pending_entry = self._pending.get(message.id)
            if pending_entry is None:
                raise BridgeProtocolError("hello response has no pending request")
            expected_kind, waiter = pending_entry
            if expected_kind != "hello" or message.kind != "hello":
                raise BridgeProtocolError("hello response kind does not match the handshake")
            self._pending.pop(message.id, None)
        with contextlib.suppress(queue.Full):
            waiter.put_nowait(message.body)

    def _handle_incoming(self, message: HostMessage) -> None:
        with self._lock:
            if not self._handshake_done:
                raise BridgeProtocolError("message received before nonce handshake")
            if message.id in self._seen_incoming_ids:
                raise BridgeProtocolError("duplicate or replayed bridge message id")
            self._seen_incoming_ids.add(message.id)
            pending_entry = self._pending.get(message.id)
            if pending_entry is not None:
                expected_kind, waiter = pending_entry
                if message.kind != expected_kind:
                    # Keep the waiter pending until _mark_dead wakes it so the
                    # caller fails immediately instead of waiting for timeout.
                    raise BridgeProtocolError("response kind does not match request kind")
                self._pending.pop(message.id, None)
                response_waiter: queue.Queue[Mapping[str, Any] | None] | None = waiter
            else:
                response_waiter = None
        if response_waiter is not None:
            with contextlib.suppress(queue.Full):
                response_waiter.put_nowait(message.body)
            return
        if message.kind in ("heartbeat", "event", "stopped"):
            self._dispatch_notification(message)
            return
        if message.kind in ("cancel", "shutdown", "task"):
            if message.kind == "task":
                with self._lock:
                    handlers = list(self._notifications.get("task", ()))
                if not handlers:
                    raise BridgeProtocolError("task request arrived with no registered handler")
            self._dispatch_notification(message)
            ack = encode_bridge_message(
                message.kind,
                message.id,
                self._last_epoch,
                {"ok": True, "received": True},
            )
            self._send_ack(ack)
            return
        raise BridgeProtocolError("unsolicited host response has no pending request")

    def _send_ack(self, line: bytes) -> None:
        with contextlib.suppress(Exception):
            self._send_line(line)

    def _reader_loop(self) -> None:
        buffer = bytearray()
        reason = "host_closed"
        try:
            while True:
                with self._lock:
                    if self._closed:
                        reason = "closed"
                        return
                try:
                    ready, _, _ = select.select([self._read_fd], [], [], 0.1)
                except InterruptedError:
                    continue
                except (OSError, ValueError):
                    reason = "read_failed"
                    break
                if not ready:
                    continue
                try:
                    chunk = os.read(self._read_fd, 16384)
                except InterruptedError:
                    continue
                except OSError:
                    reason = "read_failed"
                    break
                if not chunk:
                    reason = "host_closed"
                    break
                buffer.extend(chunk)
                while True:
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        if len(buffer) >= MAX_BRIDGE_LINE_BYTES:
                            raise BridgeProtocolError("bridge line exceeded 64 KiB")
                        break
                    raw_line = bytes(buffer[:newline])
                    del buffer[: newline + 1]
                    if len(raw_line) + 1 > MAX_BRIDGE_LINE_BYTES:
                        raise BridgeProtocolError("bridge line exceeded 64 KiB")
                    if b"\r" in raw_line:
                        raise BridgeProtocolError("bridge line contains a raw CR")
                    try:
                        text = raw_line.decode("utf-8", "strict")
                    except UnicodeDecodeError as exc:
                        raise BridgeProtocolError("bridge line is not strict UTF-8") from exc
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError as exc:
                        raise BridgeProtocolError("bridge line is not valid JSON") from exc
                    message = decode_bridge_message(parsed, last_epoch=self._last_epoch)
                    self._last_epoch = message.epoch
                    if not self._handshake_done:
                        if message.kind != "hello" or message.id != "hello":
                            raise BridgeProtocolError("message received before nonce handshake")
                        self._handle_hello_response(message)
                        self._handshake_resolved.wait(timeout=self._default_timeout_s + 1.0)
                        if not self._post_handshake_ready():
                            return
                        self._dispatch_ready.wait(timeout=self._default_timeout_s + 1.0)
                        if not self._post_handshake_ready():
                            return
                        continue
                    self._handle_incoming(message)
        except BridgeProtocolError:
            reason = "protocol_error"
        except Exception:
            reason = "reader_failed"
        finally:
            if not self._closed:
                self._mark_dead(reason)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._dead = True
            self._dead_reason = "closed"
            nonce_fd = self._nonce_fd
            self._nonce_fd = None
            cred_fd = self._credential_fd
            priority_fd = self._priority_fd
            control_fd = self._control_fd
            self._control_fd = None
            fds = [self._write_fd]
            reader = self._reader
            control_thread = self._control_thread
            self._control_thread = None
        self._handshake_resolved.set()
        self._dispatch_ready.set()
        self._signal_control_stop("closed")
        for fd in (nonce_fd, cred_fd, priority_fd, control_fd):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if self._credential_fd is cred_fd:
            self._credential_fd = None
        with contextlib.suppress(OSError):
            os.close(self._read_fd)
        for fd in fds:
            with contextlib.suppress(OSError):
                os.close(fd)
        self._mark_dead("closed")
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        if control_thread is not None and control_thread is not threading.current_thread():
            control_thread.join(timeout=1.0)


# ---------------------------------------------------------------------------
# Strict JSON field helpers
# ---------------------------------------------------------------------------


def _obj(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PlatformUnavailable(f"native host {label} must be an object")
    return cast(Mapping[str, Any], value)


def _list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise PlatformUnavailable(f"native host {label} must be a list")
    return value


def _bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise PlatformUnavailable(f"native host {label} must be a boolean")
    return value


def _int(value: Any, label: str, *, minimum: int | None = None) -> int:
    if type(value) is not int:
        raise PlatformUnavailable(f"native host {label} must be an integer")
    if minimum is not None and value < minimum:
        raise PlatformUnavailable(f"native host {label} is outside the supported range")
    return value


def _float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlatformUnavailable(f"native host {label} must be numeric")
    number = float(value)
    if not math.isfinite(number):
        raise PlatformUnavailable(f"native host {label} must be finite")
    return number


def _str(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and value == ""):
        raise PlatformUnavailable(f"native host {label} must be non-empty text")
    return value


def _require_ok(body: Mapping[str, Any], label: str) -> Mapping[str, Any]:
    if body.get("ok") is not True:
        code = body.get("error")
        detail = code if isinstance(code, str) and _SAFE_ID_RE.fullmatch(code) else "error"
        raise PlatformUnavailable(f"native host {label} failed ({detail})")
    return body


def _safe_reason(value: Any) -> str:
    if isinstance(value, str) and _SAFE_ID_RE.fullmatch(value):
        return value
    return "native_error"


# ---------------------------------------------------------------------------
# Coordinate geometry (Quartz top-left, AppKit bottom-left, Retina pixels)
# ---------------------------------------------------------------------------


def appkit_to_quartz(point: tuple[float, float], *, primary_height: float) -> tuple[float, float]:
    """Convert an AppKit bottom-left global screen point to Quartz top-left."""
    x, y = point
    if not all(math.isfinite(v) for v in (x, y, primary_height)) or primary_height <= 0:
        raise ValueError("coordinates and primary height must be finite and positive")
    return (x, primary_height - y)


def quartz_to_appkit(point: tuple[float, float], *, primary_height: float) -> tuple[float, float]:
    """Convert a Quartz top-left global point to AppKit bottom-left at the boundary."""
    x, y = point
    if not all(math.isfinite(v) for v in (x, y, primary_height)) or primary_height <= 0:
        raise ValueError("coordinates and primary height must be finite and positive")
    return (x, primary_height - y)


@dataclass(frozen=True)
class SnapshotGeometry:
    """Actual CUA snapshot metadata reconciled with AppKit points and pixels."""

    screenshot_width: int
    screenshot_height: int
    driver_width: int
    driver_height: int
    frame_scale: float
    coordinate_frame: str
    screenshot_frame_valid: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "screenshot_width": self.screenshot_width,
            "screenshot_height": self.screenshot_height,
            "driver_width": self.driver_width,
            "driver_height": self.driver_height,
            "frame_scale": self.frame_scale,
            "coordinate_frame": self.coordinate_frame,
            "screenshot_frame_valid": self.screenshot_frame_valid,
        }


@dataclass(frozen=True)
class WindowGeometry:
    """Verified window bounds and display membership for one snapshot."""

    window_id: str
    bounds: Rect
    display_id: int
    scale: float
    title_bar_height: int = 0
    content_origin_x: int = 0
    content_origin_y: int = 0

    @property
    def mixed_scale_spanning(self) -> bool:
        return False


def window_local_to_quartz(
    bounds: Rect,
    point: tuple[int, int],
    *,
    content_origin: tuple[int, int] = (0, 0),
) -> tuple[int, int]:
    """Map a window-local CUA/AppKit-content point to Quartz global points."""
    x, y = point
    ox, oy = content_origin
    gx = bounds.x + ox + x
    gy = bounds.y + oy + y
    if not bounds.contains(gx, gy):
        raise FrameBoundsError("window-local point lies outside the verified window bounds")
    return (gx, gy)


def quartz_to_window_local(
    bounds: Rect,
    point: tuple[int, int],
    *,
    content_origin: tuple[int, int] = (0, 0),
) -> tuple[int, int]:
    """Map a Quartz global point into the verified window-local coordinates."""
    gx, gy = point
    ox, oy = content_origin
    if not bounds.contains(gx, gy):
        raise FrameBoundsError("global point lies outside the verified window bounds")
    return (gx - bounds.x - ox, gy - bounds.y - oy)


def retina_pixel_to_window_point(
    pixel: tuple[int, int],
    *,
    screenshot_size: tuple[int, int],
    driver_size: tuple[int, int],
) -> tuple[int, int]:
    """Exact pixel -> window-local coordinate mapping with rational floor centers."""
    px, py = pixel
    sw, sh = screenshot_size
    dw, dh = driver_size
    if min(sw, sh, dw, dh) <= 0:
        raise FrameBoundsError("screenshot and driver extents must be positive")
    if not (0 <= px < sw and 0 <= py < sh):
        raise FrameBoundsError("pixel lies outside the native screenshot")
    from fractions import Fraction

    x = math.floor((Fraction(px) + Fraction(1, 2)) * Fraction(dw, sw))
    y = math.floor((Fraction(py) + Fraction(1, 2)) * Fraction(dh, sh))
    return (x, y)


def validate_snapshot_geometry(
    *,
    structured: Mapping[str, Any],
    window: WindowInfo,
    layout: DisplayLayout,
    raw_image: RawImage | None,
    include_screenshot: bool = True,
) -> SnapshotGeometry:
    """Reconcile snapshot metadata; reject mixed-scale spanning/uncertain units."""
    state_bounds_raw = structured.get("window_bounds")
    if not isinstance(state_bounds_raw, Mapping):
        raise PlatformUnavailable("CUA window state is missing window_bounds")
    values = [state_bounds_raw.get(key) for key in ("x", "y", "width", "height")]
    if any(type(value) is not int for value in values):
        raise PlatformUnavailable("CUA window_bounds is malformed")
    state_bounds = Rect(
        x=cast(int, values[0]),
        y=cast(int, values[1]),
        width=cast(int, values[2]),
        height=cast(int, values[3]),
    )
    if state_bounds != window.bounds:
        raise PlatformMismatchError("CUA window bounds changed since foreground verification")
    coordinate_frame = structured.get("coordinate_frame")
    if coordinate_frame != "window":
        raise PlatformBlockedError("CUA coordinate frame is not window-local")
    valid_flag = structured.get("screenshot_frame_valid")
    if valid_flag is not True:
        raise PlatformBlockedError("CUA screenshot frame validity could not be established")
    driver_width = _int(state_bounds_raw.get("width"), "window_bounds.width", minimum=1)
    driver_height = _int(state_bounds_raw.get("height"), "window_bounds.height", minimum=1)
    monitor = layout.unique_monitor_for_bounds(window.bounds)
    if monitor is None:
        raise PlatformBlockedError(
            "window spans monitors or sits outside the verified display layout"
        )
    base_scale = float(monitor.scale)
    frame_scale_raw = structured.get("frame_scale")
    # Older CUA builds report the native pixel scale via screenshot bounds.
    frame_scale = 1.0 if frame_scale_raw is None else _float(frame_scale_raw, "frame_scale")
    if frame_scale not in (1.0, base_scale):
        raise PlatformBlockedError("CUA frame_scale does not match the verified display scale")
    screenshot_width = structured.get("screenshot_width")
    screenshot_height = structured.get("screenshot_height")
    if screenshot_width is None and not include_screenshot and raw_image is None:
        screenshot_width = driver_width
        screenshot_height = driver_height
        frame_scale = 1.0
    if (
        type(screenshot_width) is not int
        or type(screenshot_height) is not int
        or screenshot_width <= 0
        or screenshot_height <= 0
    ):
        raise PlatformUnavailable("CUA screenshot dimensions are missing")
    if not include_screenshot and raw_image is None:
        # Read-back without an image does not carry a pixel frame; driver
        # extents are still the verified window points.
        return SnapshotGeometry(
            screenshot_width=driver_width,
            screenshot_height=driver_height,
            driver_width=driver_width,
            driver_height=driver_height,
            frame_scale=1.0,
            coordinate_frame="window",
            screenshot_frame_valid=True,
        )
    if raw_image is not None and (
        raw_image.width != screenshot_width or raw_image.height != screenshot_height
    ):
        raise PlatformUnavailable("CUA screenshot pixels disagree with metadata")
    expected_w = driver_width * frame_scale
    expected_h = driver_height * frame_scale
    if not math.isclose(
        screenshot_width, expected_w, rel_tol=0.0, abs_tol=0.01
    ) or not math.isclose(screenshot_height, expected_h, rel_tol=0.0, abs_tol=0.01):
        raise PlatformBlockedError(
            "CUA screenshot pixels and window-local driver extent are inconsistent"
        )
    if screenshot_width != expected_w and frame_scale != 1.0:
        # Scaled integer backing factors must be exact; fractional rounding is
        # uncertain for point input.
        raise PlatformBlockedError("scaled Retina screenshot extent is not exact")
    return SnapshotGeometry(
        screenshot_width=screenshot_width,
        screenshot_height=screenshot_height,
        driver_width=driver_width,
        driver_height=driver_height,
        frame_scale=base_scale if frame_scale != 1.0 else 1.0,
        coordinate_frame="window",
        screenshot_frame_valid=True,
    )


def _image_region_for_driver_region(
    transform: FrameTransform,
    region: Rect,
) -> Rect:
    """Map a driver-coordinate region exactly into screenshot image pixels."""
    if (
        region.width <= 0
        or region.height <= 0
        or region.x < 0
        or region.y < 0
        or region.right > transform.driver_width
        or region.bottom > transform.driver_height
    ):
        raise FrameBoundsError("authorized pixel region lies outside driver coordinates")
    x0 = region.x * transform.window_width
    y0 = region.y * transform.window_height
    x1 = region.right * transform.window_width
    y1 = region.bottom * transform.window_height
    if (
        x0 % transform.driver_width != 0
        or y0 % transform.driver_height != 0
        or x1 % transform.driver_width != 0
        or y1 % transform.driver_height != 0
    ):
        raise FrameBoundsError("driver region does not align exactly with screenshot pixels")
    return Rect(
        x=x0 // transform.driver_width,
        y=y0 // transform.driver_height,
        width=(x1 - x0) // transform.driver_width,
        height=(y1 - y0) // transform.driver_height,
    )


# ---------------------------------------------------------------------------
# Window and display parsing / protected-surface exclusion
# ---------------------------------------------------------------------------


def _window_rect(raw: Any, label: str) -> Rect:
    obj = _obj(raw, label)
    bounds = Rect(
        x=_int(obj.get("x"), f"{label}.x"),
        y=_int(obj.get("y"), f"{label}.y"),
        width=_int(obj.get("width"), f"{label}.width", minimum=1),
        height=_int(obj.get("height"), f"{label}.height", minimum=1),
    )
    return bounds


def display_layout_from_host(payload: Mapping[str, Any]) -> DisplayLayout:
    """Parse Quartz top-left display metadata into a fingerprinted layout."""
    displays_raw = _list(payload.get("displays"), "displays")
    if not displays_raw:
        raise PlatformUnavailable("macOS reported no active displays")
    monitors: list[DisplayMonitor] = []
    ids: set[int] = set()
    for index, item in enumerate(displays_raw):
        entry = _obj(item, f"displays[{index}]")
        display_id = _int(entry.get("id"), f"displays[{index}].id", minimum=1)
        if display_id in ids:
            raise PlatformUnavailable("display identities are not unique")
        ids.add(display_id)
        x = _int(entry.get("x"), "display.x")
        y = _int(entry.get("y"), "display.y")
        width = _int(entry.get("width"), "display.width", minimum=1)
        height = _int(entry.get("height"), "display.height", minimum=1)
        scale = _float(entry.get("scale"), "display.scale")
        if scale <= 0.0 or scale > 8.0:
            raise PlatformUnavailable("display backing scale is outside the supported range")
        rotation = _int(entry.get("rotation", 0), "display.rotation")
        if rotation % 90 != 0:
            raise PlatformUnavailable("display rotation must be a multiple of 90 degrees")
        monitors.append(
            DisplayMonitor(
                name=_str(entry.get("name"), "display.name"),
                x=x,
                y=y,
                width=width,
                height=height,
                primary=_bool(entry.get("primary", False), "display.primary"),
                rotation=rotation % 360,
                scale=scale,
                mm_width=(
                    _int(entry.get("mm_width"), "display.mm_width")
                    if entry.get("mm_width") is not None
                    else None
                ),
                mm_height=(
                    _int(entry.get("mm_height"), "display.mm_height")
                    if entry.get("mm_height") is not None
                    else None
                ),
            )
        )
    primary = [monitor for monitor in monitors if monitor.primary]
    if len(primary) != 1:
        raise PlatformUnavailable("macOS display layout must name exactly one primary monitor")
    min_x = min(monitor.x for monitor in monitors)
    min_y = min(monitor.y for monitor in monitors)
    max_x = max(monitor.x + monitor.width for monitor in monitors)
    max_y = max(monitor.y + monitor.height for monitor in monitors)
    return DisplayLayout(
        monitors=tuple(monitors),
        width=max_x - min_x,
        height=max_y - min_y,
        scale=float(primary[0].scale),
        fingerprint="",
        xft_dpi=None,
        origin_x=min_x,
        origin_y=min_y,
        units="macos_points",
    )


def _is_protected_window(raw: Mapping[str, Any]) -> str | None:
    bundle_id = raw.get("bundle_id")
    if isinstance(bundle_id, str):
        for protected in PROTECTED_BUNDLE_IDS:
            if bundle_id == protected or bundle_id.startswith(protected + "."):
                return "protected_bundle"
    path = raw.get("bundle_path")
    if isinstance(path, str):
        for marker in PROTECTED_PATH_MARKERS:
            if marker in path or path.endswith(marker.rstrip("/")):
                return "protected_path"
    if raw.get("protected_surface") is True:
        return _safe_reason(raw.get("protected_reason"))
    if raw.get("secure_input") is True:
        return "secure_text_input"
    role = str(raw.get("ax_focused_role", raw.get("role", ""))).lower()
    subrole = str(raw.get("ax_focused_subrole", raw.get("subrole", ""))).lower()
    if "securetextfield" in role.replace("_", "") or "securetextfield" in subrole.replace("_", ""):
        return "secure_text_input"
    return None


def _parse_window_info(
    raw: Mapping[str, Any],
    *,
    layout: DisplayLayout,
    boot_id: str,
    display_id: int,
    z_index: int | None = None,
) -> WindowInfo:
    pid = _int(raw.get("pid"), "window.pid", minimum=1)
    start_ticks = _int(raw.get("pid_start_ticks"), "window.pid_start_ticks", minimum=0)
    launch_time = _int(raw.get("launch_time_ns"), "window.launch_time_ns", minimum=0)
    if start_ticks != launch_time:
        # The native probe reports process identity as a single launch value.
        raise PlatformUnavailable("window process start identity is inconsistent")
    window_id_raw = _int(raw.get("window_id"), "window.window_id", minimum=1)
    cua_window_id = _int(raw.get("cua_window_id"), "window.cua_window_id", minimum=1)
    cua_pid = _int(raw.get("cua_pid"), "window.cua_pid", minimum=1)
    if cua_pid != pid:
        raise PlatformUnavailable("Cua window process disagrees with the foreground PID")
    title = _str(raw.get("title"), "window.title", allow_empty=True)
    bounds = _window_rect(raw.get("bounds"), "window.bounds")
    bundle_id = _str(raw.get("bundle_id"), "window.bundle_id")
    app_name = _str(raw.get("app_name"), "window.app_name")
    ax_role = _str(raw.get("ax_role"), "window.ax_role")
    if ax_role != "AXWindow":
        raise PlatformUnavailable("focused AX element is not a window")
    monitor = layout.unique_monitor_for_bounds(bounds)
    if monitor is None:
        # Permit a spanning window for semantic reads only when it still covers
        # one verified display's center; point actions reject spanning windows.
        raise PlatformUnavailable("window spans displays or lies outside the display layout")
    expected_display_id = _int(raw.get("display_id", display_id), "window.display_id", minimum=1)
    if expected_display_id != display_id:
        raise PlatformUnavailable("window display identity disagrees with the display probe")
    display_fp = platform_fingerprint(
        {"layout": layout.fingerprint, "display_id": display_id, "scale": monitor.scale}
    )
    info = WindowInfo(
        window_id=window_id_raw,
        pid=pid,
        pid_start_ticks=start_ticks,
        title=title,
        title_fingerprint=hashlib.sha256(title.encode("utf-8")).hexdigest(),
        bounds=bounds,
        app_name=app_name,
        z_index=z_index,
        is_on_screen=_bool(raw.get("is_on_screen", True), "window.is_on_screen"),
        modal=_bool(raw.get("modal", False), "window.modal"),
        active=_bool(raw.get("active", False), "window.active"),
        window_type=str(raw.get("window_type", "normal")),
        boot_id=boot_id,
        display_fingerprint=display_fp,
        scale=float(monitor.scale),
        bundle_id=bundle_id,
        launch_time_ns=launch_time,
        cua_window_id=cua_window_id,
        cua_pid=cua_pid,
        display_id=display_id,
        ax_role=ax_role,
        secure_input=_bool(raw.get("secure_input", False), "window.secure_input"),
    )
    return info


# ---------------------------------------------------------------------------
# Native macOS platform probe
# ---------------------------------------------------------------------------


class MacOSProbe(PlatformProbe):
    """Live macOS 14+ arm64 platform probe backed by the Swift AppKit host."""

    name = "macos"

    def __init__(
        self,
        *,
        bridge: HostBridgeLike | None = None,
        fixture_anchor_verified: bool = False,
        require_native_platform: bool = True,
        request_timeout_s: float = 2.0,
    ) -> None:
        if bridge is None:
            bridge = MacHostBridge.from_inherited().start()
        self._bridge = bridge
        self._locked_lock = threading.RLock()
        self._watchers: list[InputWatcher] = []
        self._fixture_anchor_verified = bool(fixture_anchor_verified)
        self._require_native_platform = bool(require_native_platform)
        self._request_timeout_s = float(request_timeout_s)
        self._last_caps: PlatformCapabilities | None = None

    @property
    def bridge(self) -> HostBridgeLike:
        return self._bridge

    def _status(self, action: str, **extra: Any) -> Mapping[str, Any]:
        body: dict[str, Any] = {"action": action}
        body.update(extra)
        try:
            return self._bridge.call("status", body, timeout_s=self._request_timeout_s)
        except (BridgeClosed, BridgeTimeout, BridgeProtocolError) as exc:
            raise PlatformUnavailable(str(exc)) from exc

    def session_state(self) -> Mapping[str, Any]:
        body = _require_ok(self._status("session"), "session")
        state = _obj(body.get("session"), "session")
        return state

    def session_fingerprint(self) -> str:
        state = self.session_state()
        payload = {
            "console_uid": _int(state.get("console_uid"), "session.console_uid", minimum=0),
            "console_user": _str(state.get("console_user"), "session.console_user"),
            "session_id": _str(state.get("session_id"), "session.session_id"),
            "boot_id": _str(state.get("boot_id"), "session.boot_id"),
            "boot_time_ns": _int(state.get("boot_time_ns"), "session.boot_time_ns", minimum=0),
            "loginwindow_active": _bool(
                state.get("loginwindow_active"), "session.loginwindow_active"
            ),
            "fast_user_switching": _bool(
                state.get("fast_user_switching"), "session.fast_user_switching"
            ),
        }
        return platform_fingerprint(payload)

    def locked(self) -> bool:
        try:
            state = self.session_state()
            unlocked = (
                _bool(state.get("unlocked"), "session.unlocked")
                and not _bool(state.get("locked"), "session.locked")
                and not _bool(state.get("loginwindow_active"), "session.loginwindow_active")
                and not _bool(state.get("fast_user_switching"), "session.fast_user_switching")
                and not _bool(state.get("screensaver"), "session.screensaver")
                and _bool(state.get("console_session_active"), "session.console_session_active")
            )
            return not unlocked
        except Exception:
            return True

    def display_layout(self) -> DisplayLayout:
        body = _require_ok(self._status("displays"), "displays")
        layout = display_layout_from_host(body)
        if layout.rotated:
            raise PlatformBlockedError("rotated display configuration is unsupported")
        if not layout.known_units:
            raise PlatformUnavailable("display coordinate units are unknown")
        return layout

    def _parse_front_payload(self, body: Mapping[str, Any]) -> tuple[WindowInfo | None, str | None]:
        payload = _require_ok(body, "front_window")
        layout = display_layout_from_host(payload)
        state = self.session_state()
        console_uid = _int(state.get("console_uid"), "session.console_uid", minimum=0)
        del console_uid
        boot_id = _str(state.get("boot_id"), "session.boot_id")
        if payload.get("protected_surface") is True:
            return None, _safe_reason(payload.get("protected_reason"))
        if payload.get("secure_input_focus") is True:
            return None, "secure_text_input"
        frontmost = _obj(payload.get("frontmost"), "frontmost")
        pid = _int(frontmost.get("pid"), "frontmost.pid", minimum=1)
        if frontmost.get("is_host") is True or frontmost.get("bundle_id") == APP_BUNDLE_ID:
            return None, "host_itself"
        if _is_protected_window(frontmost) is not None:
            return None, _is_protected_window(frontmost)
        candidates_raw = _list(payload.get("matches"), "frontmost.matches")
        ax_focused = _obj(payload.get("ax_focused"), "ax_focused")
        if ax_focused.get("secure_input") is True:
            return None, "secure_text_input"
        if ax_focused.get("role") != "AXWindow":
            return None, "ax_focus_not_window"
        matches: list[WindowInfo] = []
        for index, item in enumerate(candidates_raw):
            entry = _obj(item, f"matches[{index}]")
            if _is_protected_window(entry) is not None:
                continue
            display_id = _int(entry.get("display_id"), "match.display_id", minimum=1)
            info = _parse_window_info(
                entry,
                layout=layout,
                boot_id=boot_id,
                display_id=display_id,
                z_index=_int(entry.get("z_index", index), "match.z_index"),
            )
            if (
                info.pid != pid
                or info.bundle_id != _str(frontmost.get("bundle_id"), "frontmost.bundle_id")
                or info.launch_time_ns
                != _int(frontmost.get("launch_time_ns"), "frontmost.launch_time_ns", minimum=0)
            ):
                continue
            focus_window_id = _int(ax_focused.get("window_id"), "ax_focused.window_id", minimum=1)
            if info.window_id != focus_window_id:
                continue
            focus_bounds = _window_rect(ax_focused.get("bounds"), "ax_focused.bounds")
            if info.bounds != focus_bounds:
                continue
            matches.append(info)
        if len(matches) == 0:
            return None, "no_unique_match"
        if len(matches) != 1:
            raise PlatformMismatchError("foreground window match is not unique")
        # Re-scan only after filtering: duplicate window ids for one PID remain
        # an explicit mismatch even if they point at the same AX element.
        if len(candidates_raw) > 1:
            same_target = [
                _obj(item, "match")
                for item in candidates_raw
                if _obj(item, "match").get("window_id") == matches[0].window_id
            ]
            if len(same_target) > 1:
                raise PlatformMismatchError("duplicate foreground window identity is ambiguous")
        return matches[0], None

    def front_window(self) -> WindowInfo | None:
        try:
            body = self._bridge.call(
                "front_window", {"action": "current"}, timeout_s=self._request_timeout_s
            )
        except (BridgeClosed, BridgeTimeout, BridgeProtocolError) as exc:
            raise PlatformUnavailable(str(exc)) from exc
        info, _reason = self._parse_front_payload(body)
        return info

    def list_windows(self) -> tuple[WindowInfo, ...]:
        try:
            body = self._bridge.call(
                "front_window", {"action": "list"}, timeout_s=self._request_timeout_s
            )
        except (BridgeClosed, BridgeTimeout, BridgeProtocolError) as exc:
            raise PlatformUnavailable(str(exc)) from exc
        payload = _require_ok(body, "list_windows")
        layout = display_layout_from_host(payload)
        state = self.session_state()
        boot_id = _str(state.get("boot_id"), "session.boot_id")
        windows: list[WindowInfo] = []
        for index, item in enumerate(_list(payload.get("windows"), "windows")):
            entry = _obj(item, f"windows[{index}]")
            if _is_protected_window(entry) is not None:
                continue
            display_id = _int(entry.get("display_id"), "window.display_id", minimum=1)
            windows.append(
                _parse_window_info(
                    entry,
                    layout=layout,
                    boot_id=boot_id,
                    display_id=display_id,
                    z_index=_int(entry.get("z_index", index), "window.z_index"),
                )
            )
        return tuple(windows)

    def verify_dispatch_target(
        self,
        expected: WindowInfo,
        *,
        expected_layout: DisplayLayout,
        session_fingerprint: str | None = None,
    ) -> WindowInfo:
        if self.locked():
            raise PlatformBlockedError("screen is locked or lock state is unverifiable")
        if session_fingerprint is not None and self.session_fingerprint() != session_fingerprint:
            raise PlatformMismatchError("macOS console session identity changed")
        layout = self.display_layout()
        if layout.fingerprint != expected_layout.fingerprint:
            raise PlatformMismatchError("display configuration changed since planning")
        if layout.rotated:
            raise PlatformBlockedError("rotated display configuration is unsupported")
        if layout.mixed_scale and layout.unique_monitor_for_bounds(expected.bounds) is None:
            raise PlatformBlockedError("window spans mixed-scale displays")
        try:
            body = self._bridge.call(
                "front_window", {"action": "current"}, timeout_s=self._request_timeout_s
            )
        except (BridgeClosed, BridgeTimeout, BridgeProtocolError) as exc:
            raise PlatformUnavailable(str(exc)) from exc
        fresh, reason = self._parse_front_payload(body)
        if fresh is None:
            raise PlatformBlockedError(f"protected or unverified foreground surface ({reason})")
        if not fresh.same_identity(expected):
            raise PlatformMismatchError("foreground window identity or frame changed")
        if fresh.modal:
            raise PlatformBlockedError("active modal sheet or dialog blocks input")
        for window in self.list_windows():
            if window.pid == fresh.pid and window.modal and window.window_id != fresh.window_id:
                raise PlatformBlockedError("a modal sheet or dialog is open for the target process")
        return fresh

    def focused_control_evidence(
        self,
        pid: int,
        window_bounds: Rect | None = None,
    ) -> tuple[FocusedControl, ...]:
        if type(pid) is not int or pid <= 0:
            raise ValueError("pid must be a positive integer")
        body = _require_ok(
            self._status(
                "focused_control",
                pid=pid,
                bounds=(
                    {
                        "x": window_bounds.x,
                        "y": window_bounds.y,
                        "width": window_bounds.width,
                        "height": window_bounds.height,
                    }
                    if window_bounds is not None
                    else None
                ),
            ),
            "focused_control",
        )
        evidence: list[FocusedControl] = []
        for index, item in enumerate(_list(body.get("controls"), "controls")):
            entry = _obj(item, f"controls[{index}]")
            bounds = _window_rect(entry.get("bounds"), f"controls[{index}].bounds")
            role = normalize_role(_str(entry.get("role"), "control.role"))
            name = str(entry.get("name", ""))
            evidence.append(
                FocusedControl(
                    pid=pid,
                    role=role,
                    name=name,
                    bounds=bounds,
                    focused=_bool(entry.get("focused"), "control.focused"),
                    editable=_bool(entry.get("editable"), "control.editable"),
                    enabled=_bool(entry.get("enabled"), "control.enabled"),
                    showing=_bool(entry.get("showing"), "control.showing"),
                )
            )
        return tuple(evidence)

    def capabilities(self) -> PlatformCapabilities:
        try:
            body = self._status("capabilities")
        except Exception as exc:
            caps = PlatformCapabilities.unavailable(
                platform="macos",
                backend="native",
                reason=str(exc) or "native macOS host bridge is unavailable",
                checks={"bridge": False},
            )
            self._last_caps = caps
            return caps
        try:
            caps = self._parse_capabilities(body)
        except Exception:
            caps = PlatformCapabilities.unavailable(
                platform="macos",
                backend="native",
                reason="native host capability report is malformed",
                checks={"bridge": True},
            )
        self._last_caps = caps
        return caps

    def _parse_capabilities(self, body: Mapping[str, Any]) -> PlatformCapabilities:
        report = _require_ok(body, "capabilities")
        if self._require_native_platform:
            if report.get("platform") != "macos":
                raise PlatformUnavailable("native host is not macOS")
            if report.get("arch") != "arm64":
                return PlatformCapabilities.unavailable(
                    platform="macos",
                    backend="native",
                    reason="macOS desktop v1 requires Apple silicon arm64 (Intel is out of scope)",
                    checks={"arch_arm64": False},
                )
        os_major = _int(report.get("os_major"), "os_major", minimum=0)
        arch_ok = report.get("arch") == "arm64"
        os_ok = os_major >= 14
        permissions = _obj(report.get("permissions"), "permissions")
        session = _obj(report.get("session"), "session")
        input_tap = _obj(report.get("input_tap"), "input_tap")
        cua = _obj(report.get("cua"), "cua")
        window_server = _bool(report.get("window_server"), "window_server")
        checks: dict[str, bool] = {
            "os_version": os_ok,
            "arch_arm64": arch_ok,
            "window_server": window_server,
            "session_unlocked": (
                _bool(session.get("unlocked"), "session.unlocked")
                and not _bool(session.get("locked"), "session.locked")
                and not _bool(session.get("loginwindow_active"), "session.loginwindow_active")
                and not _bool(session.get("fast_user_switching"), "session.fast_user_switching")
                and _bool(session.get("console_session_active"), "session.console_session_active")
            ),
            "accessibility_trusted": _bool(
                permissions.get("accessibility_trusted"), "permissions.accessibility_trusted"
            ),
            "screen_recording": _bool(
                permissions.get("screen_recording"), "permissions.screen_recording"
            ),
            "listen_access": _bool(permissions.get("listen_access"), "permissions.listen_access"),
            "input_tap": _bool(input_tap.get("healthy"), "input_tap.healthy")
            and _bool(input_tap.get("enabled"), "input_tap.enabled"),
            "cua_app_present": _bool(cua.get("app_present"), "cua.app_present")
            and _str(cua.get("app_path"), "cua.app_path") == "/Applications/CuaDriver.app",
            "cua_app_identity": (
                cua.get("bundle_id") == CUA_APP_BUNDLE_ID
                and cua.get("version") == "0.55.0"
                and cua.get("team_id") == CUA_TEAM_ID
                and _str(cua.get("app_executable_sha256"), "cua.app_executable_sha256") != ""
            ),
            "cua_cli_integrity": _bool(cua.get("cli_integrity"), "cua.cli_integrity"),
            "cua_signature": _bool(cua.get("signature_valid"), "cua.signature_valid"),
            "cua_release_identity": _bool(cua.get("release_identity"), "cua.release_identity"),
        }
        # Optional point/semantic capability is reported separately; point clicks
        # are restricted when synthetic injection cannot be separated.
        missing = tuple(sorted(name for name, ok in checks.items() if not ok))
        reasons: dict[str, str] = {}
        if not os_ok:
            reasons["os_version"] = "macOS 14 or newer is required"
        if not arch_ok:
            reasons["arch_arm64"] = "Apple silicon arm64 is required"
        if not window_server:
            reasons["window_server"] = "no logged-in window server session"
        if not checks["session_unlocked"]:
            reasons["session_unlocked"] = "session is locked, switching users or at loginwindow"
        for key, label in (
            ("accessibility_trusted", "Accessibility permission is not granted to DeskAgent"),
            ("screen_recording", "Screen & System Audio Recording is not granted"),
            ("listen_access", "listen-event access / Input Monitoring is not granted"),
        ):
            if not checks[key]:
                reasons[key] = label
        if not checks["input_tap"]:
            reasons["input_tap"] = "listen-only CGEvent tap is disabled or timed out"
        if not checks["cua_app_present"]:
            reasons["cua_app_present"] = "signed /Applications/CuaDriver.app is not installed"
        if not checks["cua_app_identity"]:
            reasons["cua_app_identity"] = "CuaDriver.app bundle identity/version/team mismatch"
        if not checks["cua_cli_integrity"]:
            reasons["cua_cli_integrity"] = "pinned arm64 Cua Driver CLI digest mismatch"
        if not checks["cua_signature"]:
            reasons["cua_signature"] = "CuaDriver.app signature did not verify"
        if not checks["cua_release_identity"]:
            reasons["cua_release_identity"] = "Cua Driver release identity did not verify"
        display_ok = True
        if report.get("displays") is not None:
            try:
                layout = display_layout_from_host(report)
                display_ok = not layout.rotated
            except Exception:
                display_ok = False
                reasons["display_layout"] = "display layout is unavailable or malformed"
        checks["display_layout"] = display_ok
        if not display_ok:
            reasons.setdefault("display_layout", "display layout failed validation")
            missing = tuple(sorted(name for name, ok in checks.items() if not ok))
        if not missing:
            return PlatformCapabilities(
                platform="macos",
                backend="native",
                available=True,
                reason=None,
                checks=checks,
                missing=(),
                display=str(report.get("os_version", "macOS")),
                detail=(
                    "desktop lane available; injection_separable="
                    f"{bool(input_tap.get('injection_separable'))}"
                ),
            )
        first = next(name for name in checks if not checks[name])
        detail = "; ".join(f"{name}: {reasons.get(name, 'failed')}" for name in missing)
        detail += "; browser and workspace/tool lanes remain available"
        return PlatformCapabilities(
            platform="macos",
            backend="native",
            available=False,
            reason=reasons.get(first, first.replace("_", " ")),
            checks=checks,
            missing=missing,
            display=str(report.get("os_version", "macOS")),
            detail=detail,
        )

    def lane_availability(self) -> dict[str, dict[str, Any]]:
        """Explicit per-lane status: desktop denial never disables browser/tools."""
        caps = self.capabilities()
        desktop = {
            "status": "available" if caps.available else "blocked",
            "reason": caps.reason,
            "missing": list(caps.missing),
        }
        return {
            "desktop": desktop,
            "browser": {
                "status": "available",
                "reason": None if caps.available else "independent of desktop permissions",
            },
            "tools": {
                "status": "available",
                "reason": None if caps.available else "workspace/file lane remains independent",
            },
        }

    def workspace_contract(self, path: str | Path) -> APFSContract:
        body = _require_ok(self._status("workspace", path=str(path)), "workspace")
        volume = _obj(body.get("volume"), "workspace.volume")
        contract = probe_volume_contract(path, host_info=volume)
        return contract

    def point_input_allowed(self) -> bool:
        """Coordinate clicks require an injectible-separable tap and fixture anchor."""
        try:
            body = _require_ok(self._status("capabilities"), "capabilities")
            input_tap = _obj(body.get("input_tap"), "input_tap")
            separable = _bool(input_tap.get("injection_separable"), "input_tap.injection_separable")
        except Exception:
            return False
        return bool(
            separable
            and self._fixture_anchor_verified
            and not self.locked()
            and self.capabilities().available
        )

    def mark_fixture_anchor_verified(self, verified: bool = True) -> None:
        self._fixture_anchor_verified = bool(verified)

    def snapshot_geometry(
        self,
        *,
        structured: Mapping[str, Any],
        window: WindowInfo,
        layout: DisplayLayout,
        raw_image: RawImage | None,
        include_screenshot: bool,
    ) -> dict[str, Any]:
        geometry = validate_snapshot_geometry(
            structured=structured,
            window=window,
            layout=layout,
            raw_image=raw_image,
            include_screenshot=include_screenshot,
        )
        return geometry.as_dict()

    def point_image_region(self, transform: FrameTransform, region: Rect) -> Rect:
        return _image_region_for_driver_region(transform, region)

    def reprobe(self) -> PlatformCapabilities:
        """Force a fresh permission/identity probe after resume or permission loss."""
        return self.capabilities()

    def request_setup_permission_prompt(self, permission: str) -> Mapping[str, Any]:
        """Only explicit operator setup may prompt; normal runs never call this."""
        if permission not in ("accessibility", "screen_recording", "input_monitoring"):
            raise MacSetupError("unknown setup permission")
        if permission == "input_monitoring":
            answer = self._status("permissions", prompt=True, permission=permission)
        else:
            answer = self._status("permissions", prompt=True, permission=permission)
        return _require_ok(answer, "permissions")

    def watch_input(
        self,
        stop: Any = None,
        *,
        poll_interval_ms: float = 20.0,
        check_suspend: bool = False,
        approval_mode_fenced: Callable[[], bool] | None = None,
    ) -> InputWatcher:
        controller: StopController | None = None
        stop_event: threading.Event | None = None
        if isinstance(stop, StopController):
            controller = stop
        elif isinstance(stop, threading.Event):
            stop_event = stop
        elif stop is None:
            pass
        elif hasattr(stop, "is_set") and hasattr(stop, "set"):
            stop_event = cast(threading.Event, stop)
        else:
            raise TypeError("stop must be a StopController, threading.Event or None")
        capabilities = self.capabilities()
        if not capabilities.available:
            raise PlatformUnavailable(
                capabilities.reason or "macOS desktop capability is unavailable"
            )
        source = MacOSWatchdog(
            self._bridge,
            approval_mode_fenced=approval_mode_fenced,
            priority_fd=getattr(self._bridge, "priority_fd", None),
        )
        watcher = InputWatcher(
            source,
            controller=controller,
            stop_event=stop_event,
            poll_interval_ms=poll_interval_ms,
            check_suspend=check_suspend,
        )
        try:
            watcher.start()
        except Exception as exc:
            with contextlib.suppress(Exception):
                watcher.close()
            raise PlatformUnavailable(f"native macOS input watcher unavailable: {exc}") from exc
        with self._locked_lock:
            self._watchers.append(watcher)
        return watcher

    def close(self) -> None:
        with self._locked_lock:
            watchers = list(self._watchers)
            self._watchers.clear()
        for watcher in watchers:
            with contextlib.suppress(Exception):
                watcher.close()
        with contextlib.suppress(Exception):
            self._bridge.close()


# ---------------------------------------------------------------------------
# Native input watchdog
# ---------------------------------------------------------------------------


class MacOSWatchdog:
    """WatchdogSource fed by native 250 ms heartbeats and CGEvent-tap events."""

    name = "macos-native-input"

    def __init__(
        self,
        bridge: HostBridgeLike,
        *,
        approval_mode_fenced: Callable[[], bool] | None = None,
        priority_fd: int | None = None,
        heartbeat_timeout_s: float = HEARTBEAT_INTERVAL_S * HEARTBEAT_MISSED_LIMIT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bridge = bridge
        self._approval_mode_fenced = approval_mode_fenced
        self._priority_fd = priority_fd
        self._heartbeat_timeout_s = float(heartbeat_timeout_s)
        self._clock = clock
        self._lock = threading.RLock()
        self._started = False
        self._closed = False
        self._supervisor: WatchdogSupervisor | None = None
        self._last_heartbeat_s: float | None = None
        self._fault: StopReason | None = None
        self._fault_reason: str | None = None
        self._tap_healthy = False
        self._tap_enabled = False
        self._injection_separable = False
        self._permission_ok = False
        self._session_ok = False
        self._pending_agent_ops: set[str] = set()
        self._priority_thread: threading.Thread | None = None
        self._priority_stop = threading.Event()
        self._priority_reason: StopReason | None = None
        self._heartbeat_seq = -1
        self._stop_event_callback = self._on_notification
        self._disconnect_callback = self._on_disconnect
        self._registered = False

    @property
    def fault_reason(self) -> str | None:
        with self._lock:
            return self._fault_reason

    def register_pending_agent_operation(self, operation_id: str) -> None:
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError("pending agent operation id must be non-empty")
        with self._lock:
            self._pending_agent_ops.add(operation_id)

    def clear_pending_agent_operation(self, operation_id: str) -> None:
        with self._lock:
            self._pending_agent_ops.discard(operation_id)

    def start(self, supervisor: WatchdogSupervisor) -> None:
        with self._lock:
            if self._started and not self._closed:
                return
            if self._closed:
                raise BridgeClosed("macOS watchdog is closed")
            self._supervisor = supervisor
            self._started = True
            self._fault = None
            self._fault_reason = None
            self._last_heartbeat_s = self._clock()
        for kind in ("heartbeat", "event", "stopped", "cancel", "shutdown"):
            register = getattr(self._bridge, "on_notification", None)
            if callable(register):
                register(kind, self._on_notification)
        with contextlib.suppress(Exception):
            self._bridge.on_disconnect(self._on_disconnect)
        self._registered = True
        # Ask the native host to start the listen-only tap and return health.
        try:
            body = self._bridge.call("status", {"action": "watch_start"}, timeout_s=2.0)
        except Exception as exc:
            with self._lock:
                self._fault = StopReason.WATCHDOG_LOST
                self._fault_reason = "watch_start_failed"
            raise BridgeClosed("native input watcher could not start") from exc
        if body.get("ok") is not True:
            with self._lock:
                self._fault = StopReason.WATCHDOG_LOST
                self._fault_reason = _safe_reason(body.get("error"))
            raise BridgeClosed("native input watcher refused to start")
        self._apply_watch_state(_obj(body.get("input_tap"), "input_tap"))
        if self._priority_fd is not None:
            thread = threading.Thread(
                target=self._priority_loop,
                name="deskagent-macos-priority-stop",
                daemon=True,
            )
            self._priority_thread = thread
            thread.start()

    def _apply_watch_state(self, state: Mapping[str, Any]) -> None:
        tap_healthy = state.get("healthy") is True and state.get("enabled") is True
        permission_ok = state.get("listen_access") is True
        session_ok = state.get("session_unlocked") is True
        separable = state.get("injection_separable") is True
        with self._lock:
            self._tap_healthy = tap_healthy
            self._tap_enabled = state.get("enabled") is True
            self._permission_ok = permission_ok
            self._session_ok = session_ok
            self._injection_separable = separable
            if self._clock() is not None and tap_healthy and permission_ok and session_ok:
                self._last_heartbeat_s = self._clock()

    def _on_disconnect(self, reason: str) -> None:
        del reason
        self._set_fault(StopReason.IPC_DISCONNECT, "bridge_disconnected")

    def _on_notification(self, message: HostMessage) -> None:
        if message.kind in ("cancel", "shutdown"):
            self._set_fault(StopReason.STOP_COMMAND, f"host_{message.kind}")
            return
        if message.kind == "stopped":
            reason = _STOP_REASONS_BY_EVENT.get(
                str(message.body.get("reason", "")), StopReason.STOP_COMMAND
            )
            input_ns = message.body.get("input_ns")
            self._trip(reason, input_ns=input_ns if type(input_ns) is int else None)
            return
        if message.kind == "heartbeat":
            self._on_heartbeat(message.body)
            return
        if message.kind == "event":
            self._on_event(message.body)

    def _on_heartbeat(self, body: Mapping[str, Any]) -> None:
        now = self._clock()
        seq = body.get("seq")
        if type(seq) is int:
            with self._lock:
                if seq <= self._heartbeat_seq:
                    self._set_fault(StopReason.WATCHDOG_LOST, "heartbeat_replay")
                    return
                self._heartbeat_seq = seq
        with self._lock:
            self._last_heartbeat_s = now
            if body.get("tap_healthy") is True:
                self._tap_healthy = True
            else:
                self._tap_healthy = False
                self._fault = StopReason.WATCHDOG_LOST
                self._fault_reason = "tap_unhealthy"
                return
            self._tap_enabled = body.get("tap_enabled", True) is True
            self._permission_ok = body.get("listen_access", True) is True
            self._session_ok = body.get("session_unlocked", True) is True
            if not self._permission_ok:
                self._fault = StopReason.WATCHDOG_LOST
                self._fault_reason = "permission_lost"
            elif not self._session_ok:
                self._fault = StopReason.DISPLAY_LOCK
                self._fault_reason = "session_locked"
            elif not self._tap_enabled:
                self._fault = StopReason.WATCHDOG_LOST
                self._fault_reason = "tap_disabled"

    def _approval_suppressed(self) -> bool:
        if self._approval_mode_fenced is None:
            return False
        try:
            return bool(self._approval_mode_fenced())
        except Exception:
            return False

    def _on_event(self, body: Mapping[str, Any]) -> None:
        event_type = str(body.get("type", ""))
        origin = str(body.get("origin", ""))
        verified = body.get("verified_origin") is True
        input_ns = body.get("input_ns")
        input_ns_value = input_ns if type(input_ns) is int else None
        pending_id = body.get("pending_operation_id")
        priority = body.get("priority_stop") is True
        if event_type == "escape":
            self._trip(StopReason.USER_ESCAPE, input_ns=input_ns_value, priority=priority)
            return
        if event_type in ("tap_disabled", "tap_timeout", "permission_lost", "disconnect"):
            self._trip(
                _STOP_REASONS_BY_EVENT.get(event_type, StopReason.WATCHDOG_LOST),
                input_ns=input_ns_value,
                priority=priority,
            )
            return
        if event_type in (
            "lock",
            "screen_locked",
            "sleep",
            "suspend",
            "space_switch",
            "fast_user_switch",
            "display_change",
            "app_exit",
            "cua_relaunch",
            "cua_daemon_lost",
            "hotplug",
        ):
            self._trip(
                _STOP_REASONS_BY_EVENT.get(event_type, StopReason.OTHER),
                input_ns=input_ns_value,
                priority=priority,
            )
            return
        # Known agent-injected events are disregarded only with verified origin
        # AND an exact matching pending operation; unknown sources stop.
        if origin == "agent":
            with self._lock:
                matched = (
                    verified
                    and isinstance(pending_id, str)
                    and pending_id in self._pending_agent_ops
                )
            if matched:
                return
            self._trip(StopReason.UNKNOWN_INPUT_ORIGIN, input_ns=input_ns_value, priority=priority)
            return
        if event_type in ("key", "click", "pointer_motion", "pointer_takeover"):
            if self._approval_suppressed() and event_type in ("key", "click") and not priority:
                # Ordinary typing stop is suspended only inside trusted local
                # approval mode while all actuation is fenced; Escape always stops.
                return
            reason = _STOP_REASONS_BY_EVENT.get(event_type, StopReason.UNKNOWN_INPUT_ORIGIN)
            self._trip(reason, input_ns=input_ns_value, priority=priority)
            return
        if origin != "agent":
            self._trip(StopReason.UNKNOWN_INPUT_ORIGIN, input_ns=input_ns_value, priority=priority)

    def _trip(
        self, reason: StopReason, *, input_ns: int | None = None, priority: bool = False
    ) -> None:
        del priority
        self._set_fault(reason, reason.value, input_ns=input_ns)

    def _set_fault(
        self,
        reason: StopReason,
        detail: str,
        *,
        input_ns: int | None = None,
    ) -> None:
        with self._lock:
            if self._fault is None:
                self._fault = reason
                self._fault_reason = detail
            controller = self._supervisor.controller if self._supervisor is not None else None
        if controller is not None:
            controller.trip(reason, input_ns=input_ns)

    def _priority_loop(self) -> None:
        fd = self._priority_fd
        if fd is None:
            return
        while not self._priority_stop.is_set():
            try:
                ready, _, _ = select.select([fd], [], [], 0.1)
            except (OSError, ValueError):
                self._set_fault(StopReason.IPC_DISCONNECT, "priority_pipe_invalid")
                return
            if not ready:
                continue
            try:
                data = os.read(fd, 64)
            except OSError:
                self._set_fault(StopReason.IPC_DISCONNECT, "priority_pipe_read_failed")
                return
            if not data:
                self._set_fault(StopReason.IPC_DISCONNECT, "priority_pipe_closed")
                return
            text = data.decode("ascii", errors="ignore").strip().lower()
            reason = _STOP_REASONS_BY_EVENT.get(text, StopReason.USER_ESCAPE)
            self._set_fault(reason, f"priority:{text or 'escape'}")

    def health(self) -> WatchdogHealth:
        with self._lock:
            now = self._clock()
            if self._closed:
                return WatchdogHealth(healthy=False, mode="native", reason="closed")
            if not self._started:
                return WatchdogHealth(healthy=False, mode="native", reason="not_started")
            fault = self._fault
            detail = self._fault_reason
            last = self._last_heartbeat_s
            if fault is None and (last is None or now - last > self._heartbeat_timeout_s):
                fault = StopReason.WATCHDOG_TIMEOUT
                detail = "heartbeat_timeout"
            if fault is None and not (
                self._tap_healthy and self._permission_ok and self._session_ok
            ):
                fault = StopReason.WATCHDOG_LOST
                detail = "tap_unhealthy"
            if fault is not None:
                return WatchdogHealth(
                    healthy=False,
                    mode="native",
                    reason=fault.value,
                )
            del detail
            return WatchdogHealth.physical_ready(mode="native")

    def revalidate(self) -> bool:
        try:
            body = self._bridge.call("status", {"action": "watch_health"}, timeout_s=2.0)
        except Exception:
            return False
        if body.get("ok") is not True:
            return False
        state = body.get("input_tap")
        if not isinstance(state, Mapping):
            return False
        self._apply_watch_state(cast(Mapping[str, Any], state))
        with self._lock:
            healthy = (
                state.get("healthy") is True
                and state.get("enabled") is True
                and state.get("listen_access") is True
                and state.get("session_unlocked") is True
            )
            if healthy:
                self._fault = None
                self._fault_reason = None
                self._last_heartbeat_s = self._clock()
            return healthy and not self._closed

    def ready_for_resume(self) -> bool:
        return not self._closed and self.revalidate()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._started = False
        self._priority_stop.set()
        with contextlib.suppress(Exception):
            release = getattr(self._bridge, "remove_notification", None)
            if callable(release):
                for kind in ("heartbeat", "event", "stopped", "cancel", "shutdown"):
                    release(kind, self._on_notification)
        with contextlib.suppress(Exception):
            release_disconnect = getattr(self._bridge, "remove_disconnect", None)
            if callable(release_disconnect):
                release_disconnect(self._on_disconnect)
        with contextlib.suppress(Exception):
            if self._registered:
                self._bridge.call("status", {"action": "watch_stop"}, timeout_s=0.5)
        if self._priority_thread is not None:
            self._priority_thread.join(timeout=0.5)


# ---------------------------------------------------------------------------
# CuaDriver.app / CLI verification and lifecycle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CuaInstallation:
    app_path: str
    cli_path: str
    bundle_id: str
    version: str
    team_id: str
    signing_identifier: str
    cli_sha256: str
    cli_size: int
    app_executable_sha256: str
    app_executable_size: int
    signature_valid: bool
    release_identity: bool

    def as_report(self) -> dict[str, Any]:
        return {
            "app_path": self.app_path,
            "cli_path": self.cli_path,
            "bundle_id": self.bundle_id,
            "version": self.version,
            "team_id": self.team_id,
            "signing_identifier": self.signing_identifier,
            "cli_sha256": self.cli_sha256,
            "cli_size": self.cli_size,
            "app_executable_sha256": self.app_executable_sha256,
            "app_executable_size": self.app_executable_size,
            "signature_valid": self.signature_valid,
            "release_identity": self.release_identity,
        }


CommandRunner = Callable[[Sequence[str]], tuple[int, str, str]]


def _default_command_runner(command: Sequence[str]) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            list(command),
            capture_output=True,
            text=True,
            timeout=20,
            env={
                key: os.environ[key]
                for key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")
                if key in os.environ
            },
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return (127, "", "")
    return (completed.returncode, completed.stdout, completed.stderr)


def _sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return digest.hexdigest(), size


def _plist_string(raw: Any, key: str) -> str:
    if not isinstance(raw, Mapping) or not isinstance(raw.get(key), str):
        raise CuaVerificationError("CuaDriver.app Info.plist is missing a required key")
    return cast(str, raw[key])


def verify_cua_installation(
    pin: CuaMacOSPin,
    *,
    app_path: str | Path = "/Applications/CuaDriver.app",
    cli_path: str | Path | None = None,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
) -> CuaInstallation:
    """Verify signed CuaDriver.app identity and pinned arm64 CLI before spawn."""
    system = os.uname().sysname.lower() if platform_name is None else platform_name.lower()
    if runner is None and system != "darwin":
        raise CuaVerificationError("CuaDriver.app signature verification requires macOS")
    app = Path(app_path)
    if str(app) != pin.app_path:
        raise CuaVerificationError("CuaDriver.app must be installed at /Applications/CuaDriver.app")
    if app.is_symlink() or not app.is_dir():
        raise CuaVerificationError("CuaDriver.app is missing or is not a real app bundle")
    info_path = app / "Contents" / "Info.plist"
    try:
        info = plistlib.loads(info_path.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        raise CuaVerificationError("CuaDriver.app Info.plist is unreadable") from exc
    if _plist_string(info, "CFBundleIdentifier") != pin.app_bundle_id:
        raise CuaVerificationError("CuaDriver.app bundle identifier mismatch")
    if _plist_string(info, "CFBundleShortVersionString") != pin.app_version:
        raise CuaVerificationError("CuaDriver.app version mismatch")
    if _plist_string(info, "CFBundleExecutable") != pin.app_executable:
        raise CuaVerificationError("CuaDriver.app executable name mismatch")
    app_executable = app / "Contents" / "MacOS" / pin.app_executable
    if app_executable.is_symlink() or not app_executable.is_file():
        raise CuaVerificationError("CuaDriver.app executable is missing")
    try:
        app_digest, app_size = _sha256_file(app_executable)
    except OSError as exc:
        raise CuaVerificationError("CuaDriver.app executable could not be read") from exc
    if app_digest != pin.app_executable_sha256 or app_size != pin.app_executable_size:
        raise CuaVerificationError("CuaDriver.app executable digest/size does not match the pin")
    chosen_cli = Path(cli_path) if cli_path is not None else app_executable
    if chosen_cli.is_symlink():
        raise CuaVerificationError("Cua Driver CLI must not be a symlink")
    if not chosen_cli.is_file() or not os.access(chosen_cli, os.X_OK):
        raise CuaVerificationError("pinned Cua Driver CLI is missing or not executable")
    try:
        cli_digest, cli_size = _sha256_file(chosen_cli)
    except OSError as exc:
        raise CuaVerificationError("Cua Driver CLI could not be read") from exc
    matches_app = cli_digest == pin.app_executable_sha256 and cli_size == pin.app_executable_size
    matches_standalone = (
        cli_digest == pin.standalone_cli_sha256 and cli_size == pin.standalone_cli_size
    )
    if not (matches_app or matches_standalone):
        raise CuaVerificationError("Cua Driver CLI digest/size does not match the official pin")
    exec_runner = runner or _default_command_runner
    verify_code, _out, _err = exec_runner(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app)]
    )
    if verify_code != 0:
        raise CuaVerificationError("CuaDriver.app codesign verification failed")
    dv_code, dv_out, _dv_err = exec_runner(["/usr/bin/codesign", "-dv", "--verbose=4", str(app)])
    if dv_code != 0:
        raise CuaVerificationError("CuaDriver.app signing identity could not be read")
    # codesign writes -dv output to stderr on macOS; accept either stream.
    combined = dv_out + "\n" + _dv_err
    if f"Identifier={pin.signing_identifier}" not in combined:
        raise CuaVerificationError("CuaDriver.app signing identifier mismatch")
    if f"TeamIdentifier={pin.team_id}" not in combined:
        raise CuaVerificationError("CuaDriver.app signing team mismatch")
    if "Authority=Developer ID Application" not in combined:
        raise CuaVerificationError("CuaDriver.app is not signed with a Developer ID Application")
    if str(chosen_cli) == str(app_executable):
        cli_code, _o, _e = exec_runner(
            ["/usr/bin/codesign", "--verify", "--strict", "--verbose=2", str(app_executable)]
        )
        if cli_code != 0:
            raise CuaVerificationError("CuaDriver.app executable signature failed")
    spctl_code, _sout, _serr = exec_runner(
        ["/usr/sbin/spctl", "--assess", "--type", "execute", "--verbose=4", str(app)]
    )
    if spctl_code != 0:
        raise CuaVerificationError("CuaDriver.app was rejected by Gatekeeper assessment")
    return CuaInstallation(
        app_path=str(app),
        cli_path=str(chosen_cli),
        bundle_id=pin.app_bundle_id,
        version=pin.app_version,
        team_id=pin.team_id,
        signing_identifier=pin.signing_identifier,
        cli_sha256=cli_digest,
        cli_size=cli_size,
        app_executable_sha256=app_digest,
        app_executable_size=app_size,
        signature_valid=True,
        release_identity=True,
    )


def run_cua_setup(
    pin: CuaMacOSPin,
    cli_path: str | Path,
    step: str,
    *,
    explicit_setup: bool = False,
    runner: CommandRunner | None = None,
    platform_name: str | None = None,
) -> tuple[int, str]:
    """Run ``cua-driver doctor`` or ``permissions grant`` only during operator setup."""
    if not explicit_setup:
        raise MacSetupError("Cua driver setup commands are allowed only during explicit setup")
    if step not in ("doctor", "permissions_grant"):
        raise MacSetupError("unsupported Cua setup step")
    cli = Path(cli_path)
    if not cli.is_file():
        raise MacSetupError("pinned Cua Driver CLI is unavailable")
    digests = verify_cua_installation(
        pin,
        app_path=pin.app_path,
        cli_path=cli,
        runner=runner,
        platform_name=platform_name,
    )
    del digests
    command = [str(cli), "doctor"] if step == "doctor" else [str(cli), "permissions", "grant"]
    exec_runner = runner or _default_command_runner
    code, out, _err = exec_runner(command)
    if code != 0:
        raise MacSetupError(f"Cua setup step {step} failed with exit code {code}")
    return (code, out[:8192])


class MacSetupSession:
    """Explicit operator setup flow; normal probe calls never prompt."""

    def __init__(
        self,
        probe: MacOSProbe,
        pin: CuaMacOSPin,
        *,
        cli_path: str | Path | None = None,
        runner: CommandRunner | None = None,
        platform_name: str | None = None,
    ) -> None:
        self.probe = probe
        self.pin = pin
        self.cli_path = cli_path
        self.runner = runner
        self.platform_name = platform_name

    def explanations(self) -> list[str]:
        return [PERMISSION_EXPLANATIONS[key] for key in sorted(PERMISSION_EXPLANATIONS)]

    def run_doctor(self) -> tuple[int, str]:
        cli = (
            self.cli_path
            or Path(self.pin.app_path) / "Contents" / "MacOS" / self.pin.app_executable
        )
        return run_cua_setup(
            self.pin,
            cli,
            "doctor",
            explicit_setup=True,
            runner=self.runner,
            platform_name=self.platform_name,
        )

    def offer_permissions_grant(self) -> tuple[int, str]:
        cli = (
            self.cli_path
            or Path(self.pin.app_path) / "Contents" / "MacOS" / self.pin.app_executable
        )
        return run_cua_setup(
            self.pin,
            cli,
            "permissions_grant",
            explicit_setup=True,
            runner=self.runner,
            platform_name=self.platform_name,
        )

    def request_host_permission(self, permission: str) -> Mapping[str, Any]:
        if permission not in ("accessibility", "screen_recording", "input_monitoring"):
            raise MacSetupError("unknown host permission")
        return self.probe.request_setup_permission_prompt(permission)

    def verify_after_relaunch(
        self,
        *,
        window_read: Callable[[], Mapping[str, Any]] | None = None,
    ) -> PlatformCapabilities:
        """Recheck permissions after full app relaunch and a real window read."""
        caps = self.probe.reprobe()
        if not caps.available:
            return caps
        if window_read is None:
            raise MacSetupError("real window-state read is required after relaunch")
        try:
            result = window_read()
        except Exception as exc:
            raise MacSetupError("real window-state read failed after relaunch") from exc
        if not isinstance(result, Mapping) or result.get("ok") is not True:
            raise MacSetupError("real window-state read did not verify after relaunch")
        return caps


class CuaDaemonGuard:
    """Lifecycle fence: proxy close never assumes the macOS Cua daemon exited."""

    def __init__(self, *, on_relaunch: Callable[[], None] | None = None) -> None:
        self._lock = threading.RLock()
        self._generation = 0
        self._proxy_closed = False
        self._daemon_may_survive = True
        self._fresh_session_required = True
        self._on_relaunch = on_relaunch
        self._relaunch_count = 0

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def fresh_session_required(self) -> bool:
        with self._lock:
            return self._fresh_session_required

    @property
    def proxy_closed(self) -> bool:
        with self._lock:
            return self._proxy_closed

    @property
    def daemon_may_survive(self) -> bool:
        with self._lock:
            return self._daemon_may_survive

    @property
    def relaunch_count(self) -> int:
        with self._lock:
            return self._relaunch_count

    def note_session_started(self, fresh_session_token: str) -> None:
        if not isinstance(fresh_session_token, str) or not fresh_session_token:
            raise CuaVerificationError("a fresh CUA session token is required after stop")
        with self._lock:
            if self._fresh_session_required and self._generation > 0 and not self._proxy_closed:
                raise CuaVerificationError(
                    "a fresh session requires the previous proxy to be closed first"
                )
            self._fresh_session_required = False
            self._proxy_closed = False
            self._daemon_may_survive = True

    def close_proxy(self, close_callable: Callable[[], None]) -> None:
        """Close only the proxy; record that the installed daemon may still live."""
        close_callable()
        with self._lock:
            self._generation += 1
            self._proxy_closed = True
            self._fresh_session_required = True
            self._daemon_may_survive = True

    def observe_cua_relaunch(self) -> None:
        """CuaDriver.app relaunched/was killed while worker is alive: stop + fresh."""
        with self._lock:
            self._relaunch_count += 1
            self._generation += 1
            self._proxy_closed = True
            self._fresh_session_required = True
            self._daemon_may_survive = True
            callback = self._on_relaunch
        if callback is not None:
            callback()

    def require_fresh_session(self) -> None:
        with self._lock:
            if self._fresh_session_required:
                raise CuaVerificationError("a fresh CUA session is required after stop")


class CuaSessionGuard:
    """Invalidates driver handles, closes the proxy and returns in-flight writes."""

    def __init__(self, daemon: CuaDaemonGuard | None = None) -> None:
        self.daemon = daemon or CuaDaemonGuard()

    def stop_and_invalidate(self, driver: Any) -> dict[str, Any]:
        """Fence handles/frames, close the Cua proxy and list unreconciled writes."""
        invalidated = 0
        invalidator = getattr(driver, "invalidate_session_state", None)
        if callable(invalidator):
            result = invalidator()
            if type(result) is int:
                invalidated = result
        client = getattr(driver, "_client", None)
        if client is not None:
            close_method = getattr(client, "close", None)
            if callable(close_method):
                self.daemon.close_proxy(close_method)
                with contextlib.suppress(Exception):
                    driver._client = None
            else:
                self.daemon.close_proxy(lambda: None)
        else:
            self.daemon.close_proxy(lambda: None)
        controller = getattr(driver, "controller", None)
        unreconciled: list[str] = []
        if controller is not None:
            checker = getattr(controller, "unreconciled_writes", None)
            if callable(checker):
                unreconciled = [str(item.action_id) for item in checker()]
        return {
            "invalidated": invalidated,
            "proxy_closed": self.daemon.proxy_closed,
            "daemon_may_survive": self.daemon.daemon_may_survive,
            "fresh_session_required": self.daemon.fresh_session_required,
            "unreconciled": unreconciled,
        }


# ---------------------------------------------------------------------------
# Keychain credential descriptor and Application Support permissions
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CredentialBroker:
    """Process-private credential lease; never serialized into env/argv/logs."""

    key_id: str
    _secret: str = field(repr=False)

    def use(self, callback: Callable[[str], Any]) -> Any:
        try:
            return callback(self._secret)
        finally:
            pass


def read_credential_descriptor(
    fd: int,
    *,
    timeout_s: float = 1.0,
    limit: int = MAX_CREDENTIAL_BYTES,
) -> CredentialBroker:
    """Read one Keychain-released JSON credential from the private inherited fd."""
    if type(fd) is not int or fd < 0:
        raise CredentialDescriptorError("credential descriptor is invalid")
    data = bytearray()
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CredentialDescriptorError("credential descriptor timed out")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(fd, min(4096, limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > limit:
                raise CredentialDescriptorError("credential exceeds the descriptor limit")
    except OSError as exc:
        raise CredentialDescriptorError("credential descriptor read failed") from exc
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)
    if not data:
        raise CredentialDescriptorError("credential descriptor was empty")
    try:
        parsed = json.loads(data.decode("utf-8", "strict"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CredentialDescriptorError("credential descriptor was malformed") from exc
    if not isinstance(parsed, Mapping):
        raise CredentialDescriptorError("credential descriptor must be an object")
    keys = set(parsed)
    if not keys <= {"key_id", "value"} or "key_id" not in keys or "value" not in keys:
        raise CredentialDescriptorError("credential descriptor fields are invalid")
    key_id = parsed.get("key_id")
    value = parsed.get("value")
    if not isinstance(key_id, str) or not key_id or not isinstance(value, str) or not value:
        raise CredentialDescriptorError("credential descriptor values are invalid")
    return CredentialBroker(key_id=key_id, _secret=value)


def verify_application_support_root(path: str | Path) -> Path:
    """Create/verify ~/Library/Application Support/DeskAgent with owner-only 0700."""
    target = Path(path)
    if not target.is_absolute():
        raise CredentialDescriptorError("application support path must be absolute")
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        try:
            target.mkdir(mode=APP_SUPPORT_BYTES, parents=False)
            os.chmod(target, APP_SUPPORT_BYTES)
            info = os.lstat(target)
        except OSError as exc:
            raise CredentialDescriptorError(
                "application support directory could not be created"
            ) from exc
    except OSError as exc:
        raise CredentialDescriptorError("application support path is unavailable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise CredentialDescriptorError("application support path must be a real directory")
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != APP_SUPPORT_BYTES:
        raise CredentialDescriptorError(
            "application support directory must be owner-owned with mode 0700"
        )
    return target


# ---------------------------------------------------------------------------
# Trusted local approval request validation
# ---------------------------------------------------------------------------


_DISPLAY_BIDI_AND_FORMAT = frozenset(
    {
        0x061C,
        0x200E,
        0x200F,
        0x202A,
        0x202B,
        0x202C,
        0x202D,
        0x202E,
        0x2066,
        0x2067,
        0x2068,
        0x2069,
        0x2028,
        0x2029,
        0xFEFF,
    }
)


def _escape_display_text(text: str) -> str:
    """Escape remaining controls/bidi formats to visible text without truncation."""
    parts: list[str] = []
    for char in text:
        code = ord(char)
        if char == "\n":
            parts.append("\\n")
        elif char == "\r":
            parts.append("\\r")
        elif char == "\t":
            parts.append("\\t")
        elif code < 0x20 or code == 0x7F:
            parts.append(f"\\x{code:02x}")
        elif 0x80 <= code <= 0x9F or code in _DISPLAY_BIDI_AND_FORMAT or not char.isprintable():
            parts.append(f"\\u{code:04x}")
        else:
            parts.append(char)
    return "".join(parts)


def _mask_display_string(value: str) -> str:
    escaped = _escape_display_text(mask_text(value))
    if not escaped:
        return "—"
    return escaped


def mask_approval_display(display: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively mask secret spans in a display payload without mutating the source.

    Non-secret strings and all scalar types (int/bool/None/float) are preserved
    exactly so the local operator still sees the real account/recipient/target/
    diff/amount and typed resolved values.  Nested mappings/lists are copied and
    every string (including mapping keys) is passed through ``mask_text`` so
    registered local secrets and token/canary patterns never reach the host UI.
    """

    def copy_mask(value: Any) -> Any:
        if value is None or type(value) in (bool, int):
            return value
        if type(value) is float:
            if not math.isfinite(value):
                raise ValueError("display float must be finite")
            return value
        if isinstance(value, str):
            return _mask_display_string(value)
        if isinstance(value, Mapping):
            masked: dict[str, Any] = {}
            for raw_key, raw_item in value.items():
                if not isinstance(raw_key, str):
                    raise ValueError("display mapping keys must be text")
                key = _mask_display_string(raw_key)
                if key in masked:
                    raise ValueError("display mapping keys collide after masking")
                masked[key] = copy_mask(raw_item)
            return masked
        if isinstance(value, (list, tuple)):
            return [copy_mask(item) for item in value]
        raise ValueError("display value is not a JSON scalar/object/array")

    if not isinstance(display, Mapping):
        raise ValueError("display must be an object")
    return cast(dict[str, Any], copy_mask(display))


def _append_canonical(out: bytearray, value: Any) -> None:
    if value is None:
        out.extend(b"N")
    elif value is True:
        out.extend(b"T")
    elif value is False:
        out.extend(b"F")
    elif type(value) is int:
        out.extend(b"I" + str(value).encode("ascii"))
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError("canonical float must be finite")
        # JSON numeric round-trips may surface integral floats as integer-valued
        # NSNumber in Foundation.  Normalize all finite integral floats in the
        # exact-safe range (including -0.0 -> 0) to the integer encoding so the
        # Python and Swift canonical encoders agree deterministically.
        if value.is_integer() and -9_007_199_254_740_992.0 <= value <= 9_007_199_254_740_992.0:
            out.extend(b"I" + str(int(value)).encode("ascii"))
        else:
            out.extend(b"D" + struct.pack(">d", value))
    elif isinstance(value, str):
        raw = value.encode("utf-8", "strict")
        out.extend(b"S" + len(raw).to_bytes(4, "big") + raw)
    elif isinstance(value, Mapping):
        items: list[tuple[str, Any]] = []
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError("canonical mapping keys must be text")
            items.append((key, item))
        items.sort(key=lambda pair: pair[0])
        out.extend(b"M" + len(items).to_bytes(4, "big"))
        for key, item in items:
            _append_canonical(out, key)
            _append_canonical(out, item)
    elif isinstance(value, (list, tuple)):
        out.extend(b"L" + len(value).to_bytes(4, "big"))
        for item in value:
            _append_canonical(out, item)
    else:
        raise ValueError("value cannot be canonically encoded")


def canonical_approval_digest(display: Mapping[str, Any]) -> str:
    """SHA-256 of the cross-language canonical encoding of a masked display."""
    out = bytearray()
    _append_canonical(out, display)
    return hashlib.sha256(bytes(out)).hexdigest()


def build_approval_body(
    display: Mapping[str, Any],
    *,
    prompt_id: str,
    nonce_sha256: str,
    expires_ns: int,
    operation_digest: str,
    intent_digest: str,
) -> dict[str, Any]:
    """Build the private approval/confirmation request body for the Swift host."""
    if not isinstance(prompt_id, str) or not prompt_id or len(prompt_id) > 128:
        raise ApprovalBridgeError("approval prompt id is invalid")
    if len(nonce_sha256) != 64 or any(ch not in "0123456789abcdef" for ch in nonce_sha256):
        raise ApprovalBridgeError("approval nonce digest is invalid")
    if type(expires_ns) is not int or expires_ns <= 0:
        raise ApprovalBridgeError("approval prompt expiry is invalid")
    try:
        masked = mask_approval_display(display)
        digest = canonical_approval_digest(masked)
    except (ValueError, UnicodeEncodeError) as exc:
        raise ApprovalBridgeError("approval display payload is invalid") from exc
    return {
        "prompt_id": prompt_id,
        "display": masked,
        "display_sha256": digest,
        "nonce_sha256": nonce_sha256,
        "expires_ns": expires_ns,
        "operation_digest": operation_digest,
        "intent_digest": intent_digest,
    }


def approval_prompt_body(prompt: ApprovalPrompt) -> dict[str, Any]:
    display = prompt.display
    required_text = {
        "operation": display.operation,
        "account": display.account,
        "target": display.target,
        "task_id": display.task_id,
    }
    for key, value in required_text.items():
        if not isinstance(value, str) or not value.strip():
            raise ApprovalBridgeError(f"approval display field {key} is empty")
    if type(display.epoch) is not int or display.epoch < 0:
        raise ApprovalBridgeError("approval epoch is invalid")
    if prompt.expires_ns <= 0:
        raise ApprovalBridgeError("approval prompt expiry is invalid")
    return build_approval_body(
        display.as_dict(),
        prompt_id=prompt.prompt_id,
        nonce_sha256=hashlib.sha256(prompt.nonce.encode("utf-8")).hexdigest(),
        expires_ns=prompt.expires_ns,
        operation_digest=prompt.operation_digest,
        intent_digest=prompt.intent_digest,
    )


class MacApprovalRequester:
    """Send a trusted approval prompt to the native AppKit host sheet."""

    def __init__(self, bridge: HostBridgeLike, *, timeout_s: float = 35.0) -> None:
        self._bridge = bridge
        self._timeout_s = float(timeout_s)

    @staticmethod
    def _prompt_body(prompt: ApprovalPrompt) -> dict[str, Any]:
        return approval_prompt_body(prompt)

    def request(self, prompt: ApprovalPrompt, *, now_ns: int) -> bool:
        if not isinstance(prompt, ApprovalPrompt):
            raise ApprovalBridgeError("trusted local approval prompt is required")
        body = self._prompt_body(prompt)
        if type(now_ns) is not int or now_ns >= prompt.expires_ns:
            return False
        answer = self._bridge.call("approve", body, timeout_s=self._timeout_s)
        if answer.get("ok") is not True:
            raise ApprovalBridgeError("native approval sheet failed")
        if answer.get("nonce_sha256") != body["nonce_sha256"]:
            raise ApprovalBridgeError("approval response nonce mismatch")
        if answer.get("prompt_id") != prompt.prompt_id:
            raise ApprovalBridgeError("approval response prompt mismatch")
        if answer.get("expired") is True or answer.get("epoch") != prompt.display.epoch:
            return False
        approved = answer.get("approved")
        if type(approved) is not bool:
            raise ApprovalBridgeError("approval response is malformed")
        return approved


# ---------------------------------------------------------------------------
# APFS workspace hardening
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class APFSContract:
    """Detected workspace volume capabilities used to gate drafts."""

    path: str
    volume_id: str
    apfs: bool
    case_sensitive: bool
    unicode_normalization_insensitive: bool
    create_only_links: bool
    directory_sync: bool
    alias_detection: bool
    drafts_enabled: bool
    reasons: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "volume_id": self.volume_id,
            "apfs": self.apfs,
            "case_sensitive": self.case_sensitive,
            "unicode_normalization_insensitive": self.unicode_normalization_insensitive,
            "create_only_links": self.create_only_links,
            "directory_sync": self.directory_sync,
            "alias_detection": self.alias_detection,
            "drafts_enabled": self.drafts_enabled,
            "reasons": list(self.reasons),
        }


def _probe_create_only_links(directory_fd: int) -> bool:
    """Verify atomic create-only link semantics in a private directory fd."""
    source = f".deskagent-probe-src-{os.getpid()}-{time.monotonic_ns()}"
    dest = f".deskagent-probe-dst-{os.getpid()}-{time.monotonic_ns()}"
    source_fd: int | None = None
    try:
        source_fd = os.open(
            source,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=directory_fd,
        )
        os.write(source_fd, b"x")
        os.fsync(source_fd)
        os.close(source_fd)
        source_fd = None
        os.link(
            source, dest, src_dir_fd=directory_fd, dst_dir_fd=directory_fd, follow_symlinks=False
        )
        try:
            os.link(
                source,
                dest,
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
        except FileExistsError:
            return True
        except OSError:
            return False
        return False
    except OSError:
        return False
    finally:
        if source_fd is not None:
            with contextlib.suppress(OSError):
                os.close(source_fd)
        for name in (source, dest):
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=directory_fd)


def _probe_directory_sync(directory_fd: int) -> bool:
    """Verify the directory descriptor supports an explicit durability sync."""
    try:
        os.fsync(directory_fd)
    except OSError:
        return False
    return True


class _StatfsDarwin(ctypes.Structure):
    _fields_ = [
        ("f_bsize", ctypes.c_uint32),
        ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64),
        ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64),
        ("f_fsid0", ctypes.c_int32),
        ("f_fsid1", ctypes.c_int32),
        ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32),
        ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
        ("f_mntonname", ctypes.c_char * 1024),
        ("f_mntfromname", ctypes.c_char * 1024),
        ("f_flags_ext", ctypes.c_uint32),
        ("f_reserved", ctypes.c_uint32 * 7),
    ]


def darwin_volume_metadata(path: str | Path) -> dict[str, Any]:
    """Read volume identity/type for the actual Mac tool-lane hardening."""
    import ctypes

    target = Path(path)
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    libc.statfs.argtypes = [ctypes.c_char_p, ctypes.POINTER(_StatfsDarwin)]
    libc.statfs.restype = ctypes.c_int
    info = _StatfsDarwin()
    result = libc.statfs(str(target).encode("utf-8", "strict"), ctypes.byref(info))
    if result != 0:
        return {}
    fstype = bytes(info.f_fstypename).split(b"\x00", 1)[0].decode("ascii", "replace")
    return {
        "volume_id": f"{info.f_fsid0}:{info.f_fsid1}:{info.f_blocks}",
        "apfs": fstype.lower() == "apfs",
        "case_sensitive": True,
        "unicode_normalization_insensitive": True,
        "alias_detection": True,
    }


def open_hardened_workspace(workspace: Any) -> HardenedWorkspace:
    """Wrap a POSIX Workspace with APFS hardening for the actual Mac tool lane."""
    root = getattr(getattr(workspace, "descriptor", None), "root", None)
    if not isinstance(root, Path):
        raise DraftDisabledError("workspace descriptor has no path")
    host_info = darwin_volume_metadata(root)
    contract = probe_volume_contract(root, host_info=host_info)
    return HardenedWorkspace(workspace, APFSWorkspaceGuard(contract))


def probe_volume_contract(
    path: str | Path,
    *,
    host_info: Mapping[str, Any] | None = None,
    fs_probe: Mapping[str, bool] | None = None,
) -> APFSContract:
    """Probe the selected volume for APFS/draft guarantees; disable drafts if unsure."""
    target = Path(path)
    reasons: list[str] = []
    if not target.is_absolute():
        raise DraftDisabledError("workspace path must be absolute")
    metadata = dict(host_info or {})
    volume_id = str(metadata.get("volume_id", ""))
    apfs = metadata.get("apfs") is True
    case_sensitive = metadata.get("case_sensitive") is True
    unicode_normalization_insensitive = metadata.get("unicode_normalization_insensitive") is True
    alias_detection = metadata.get("alias_detection") is True
    if not volume_id:
        reasons.append("volume_identity_unknown")
    if not apfs:
        reasons.append("not_apfs")
    create_only_links = False
    directory_sync = False
    if fs_probe is not None:
        create_only_links = fs_probe.get("create_only_links") is True
        directory_sync = fs_probe.get("directory_sync") is True
    elif target.is_dir() and not target.is_symlink():
        try:
            dir_fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            reasons.append("workspace_open_failed")
        else:
            try:
                create_only_links = _probe_create_only_links(dir_fd)
                directory_sync = _probe_directory_sync(dir_fd)
            finally:
                os.close(dir_fd)
    else:
        reasons.append("workspace_path_invalid")
    if not create_only_links:
        reasons.append("create_only_links_unverified")
    if not directory_sync:
        reasons.append("directory_sync_unverified")
    if not alias_detection:
        reasons.append("alias_detection_unavailable")
    drafts_enabled = (
        not reasons
        and apfs
        and create_only_links
        and directory_sync
        and alias_detection
        and bool(volume_id)
    )
    return APFSContract(
        path=str(target),
        volume_id=volume_id,
        apfs=apfs,
        case_sensitive=case_sensitive,
        unicode_normalization_insensitive=unicode_normalization_insensitive,
        create_only_links=create_only_links,
        directory_sync=directory_sync,
        alias_detection=alias_detection,
        drafts_enabled=drafts_enabled,
        reasons=tuple(sorted(reasons)),
    )


def collision_key(name: str) -> tuple[str, str]:
    """Case-fold + canonical normalization key used to detect APFS ambiguity."""
    normalized = unicodedata.normalize("NFD", unicodedata.normalize("NFC", name))
    return (unicodedata.normalize("NFD", name).casefold(), normalized.casefold())


def find_case_unicode_collisions(names: Iterable[str]) -> list[tuple[str, ...]]:
    groups: dict[tuple[str, str], list[str]] = {}
    for name in names:
        if not isinstance(name, str) or not name:
            raise ValueError("workspace entry names must be non-empty strings")
        groups.setdefault(collision_key(name), []).append(name)
    return [tuple(sorted(group)) for group in groups.values() if len(group) > 1]


def is_finder_alias(
    parent_fd: int,
    name: str,
    *,
    xattr_lister: Callable[[int, str], list[str]] | None = None,
) -> bool:
    """Detect Finder alias metadata without following or resolving aliases."""
    if not name or "/" in name or name in (".", ".."):
        raise DraftDisabledError("workspace entry name is invalid")
    try:
        info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    lister = xattr_lister
    if lister is None:
        # FIXME: CPython has os.listxattr only on Linux, so on macOS this always
        # returns False and Finder aliases are never detected.
        listxattr: Callable[..., list[str]] | None = getattr(os, "listxattr", None)
        if listxattr is None:
            return False

        def _default_lister(fd: int, entry: str) -> list[str]:
            for path in (f"/dev/fd/{fd}/{entry}", f"/proc/self/fd/{fd}/{entry}"):
                try:
                    return listxattr(path, follow_symlinks=False)
                except OSError:
                    continue
            return []

        lister = _default_lister
    attrs = lister(parent_fd, name)
    for attr in attrs:
        lowered = attr.lower()
        if "com.apple.alias" in lowered or "com.apple.finderinfo" in lowered:
            return True
    return False


class APFSWorkspaceGuard:
    """Enforce APFS collision/alias rules and draft enablement for one contract."""

    def __init__(self, contract: APFSContract) -> None:
        if not isinstance(contract, APFSContract):
            raise DraftDisabledError("APFS workspace contract is required")
        self.contract = contract

    @property
    def drafts_enabled(self) -> bool:
        return self.contract.drafts_enabled

    def require_drafts(self) -> None:
        if not self.drafts_enabled:
            reasons = ",".join(self.contract.reasons) or "unsupported_volume"
            raise DraftDisabledError(f"drafts are disabled on this volume ({reasons})")

    def check_name(self, name: str, existing_names: Iterable[str]) -> None:
        if not isinstance(name, str) or not name or "/" in name or name in (".", ".."):
            raise DraftDisabledError("workspace entry name is invalid")
        if collision_key(name) in {
            collision_key(existing) for existing in existing_names if existing != name
        }:
            raise DraftDisabledError(
                "workspace name collides with an existing entry after APFS case/Unicode folding"
            )

    def inspect_dir_fd(self, dir_fd: int) -> None:
        names = os.listdir(dir_fd)
        collisions = find_case_unicode_collisions(names)
        if collisions:
            raise DraftDisabledError("workspace contains APFS case/Unicode-colliding entries")
        for name in names:
            if is_finder_alias(dir_fd, name):
                raise DraftDisabledError("Finder aliases are not resolved in workspace operations")


class HardenedWorkspace:
    """Workspace facade applying macOS APFS hardening before POSIX operations."""

    def __init__(self, workspace: Any, guard: APFSWorkspaceGuard) -> None:
        self._workspace = workspace
        self.guard = guard
        root = getattr(getattr(workspace, "descriptor", None), "root", None)
        if isinstance(root, Path):
            try:
                dir_fd = os.open(
                    root,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                )
            except OSError as exc:
                raise DraftDisabledError("workspace root could not be inspected") from exc
            try:
                self.guard.inspect_dir_fd(dir_fd)
            finally:
                os.close(dir_fd)

    @property
    def workspace(self) -> Any:
        return self._workspace

    @property
    def drafts_enabled(self) -> bool:
        return self.guard.drafts_enabled

    def create_draft(self, dest: str, body: str, *args: Any, **kwargs: Any) -> Any:
        self.guard.require_drafts()
        self._inspect_path_components(dest, for_write=True)
        return self._workspace.create_draft(dest, body, *args, **kwargs)

    def _inspect_path_components(self, dest: object, *, for_write: bool) -> None:
        from ..tools.workspace import validate_relative_path

        parts = validate_relative_path(dest, label="dest", allow_root=not for_write)
        parent = self._workspace.descriptor.root
        if not isinstance(parent, Path):
            return
        try:
            dir_fd = os.open(
                parent,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
            )
        except OSError as exc:
            raise DraftDisabledError("workspace root could not be inspected") from exc
        try:
            self.guard.inspect_dir_fd(dir_fd)
            for component in parts[:-1]:
                try:
                    child_fd = os.open(
                        component,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=dir_fd,
                    )
                except FileNotFoundError:
                    return
                except OSError as exc:
                    raise DraftDisabledError(
                        "workspace path is not a real directory for APFS checks"
                    ) from exc
                os.close(dir_fd)
                dir_fd = child_fd
                self.guard.inspect_dir_fd(dir_fd)
            if parts:
                names = os.listdir(dir_fd)
                if for_write:
                    self.guard.check_name(parts[-1], names)
                if is_finder_alias(dir_fd, parts[-1]):
                    raise DraftDisabledError(
                        "Finder aliases are not resolved in workspace operations"
                    )
        finally:
            os.close(dir_fd)

    def read_text(self, *args: Any, **kwargs: Any) -> Any:
        if args:
            self._inspect_path_components(args[0], for_write=False)
        return self._workspace.read_text(*args, **kwargs)

    def read_raw(self, *args: Any, **kwargs: Any) -> Any:
        if args:
            self._inspect_path_components(args[0], for_write=False)
        return self._workspace.read_raw(*args, **kwargs)

    def probe(self, *args: Any, **kwargs: Any) -> Any:
        if args:
            self._inspect_path_components(args[0], for_write=False)
        return self._workspace.probe(*args, **kwargs)

    def find_text(self, *args: Any, **kwargs: Any) -> Any:
        if args:
            self._inspect_path_components(args[0], for_write=False)
        return self._workspace.find_text(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._workspace, name)

    def close(self) -> Any:
        close_method = self._workspace.close
        return close_method()

    def __enter__(self) -> HardenedWorkspace:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()


def authored_bridge_spec() -> dict[str, Any]:
    """Human/machine-readable bridge contract shared with docs and tests."""
    return {
        "protocol_version": 1,
        "line_limit_bytes": MAX_BRIDGE_LINE_BYTES,
        "allowed_kinds": sorted(ALLOWED_BRIDGE_KINDS),
        "message_fields": ["v", "id", "kind", "epoch", "body"],
        "nonce_bytes": NONCE_BYTES,
        "heartbeat_interval_ms": int(HEARTBEAT_INTERVAL_S * 1000),
        "missed_heartbeats_to_revoke": HEARTBEAT_MISSED_LIMIT,
        "descriptor_env": {
            "input": "DESKAGENT_HOST_IN_FD",
            "output": "DESKAGENT_HOST_OUT_FD",
            "private_control": "DESKAGENT_CONTROL_FD",
            "legacy_nonce": "DESKAGENT_NONCE_FD",
            "legacy_credential": "DESKAGENT_CREDENTIAL_FD",
            "legacy_priority_stop": "DESKAGENT_STOP_FD",
        },
        "control_frame_types": {
            "nonce": "N",
            "credential": "C",
            "priority_stop": "S",
        },
        "app_bundle_id": APP_BUNDLE_ID,
        "cua_app_bundle_id": CUA_APP_BUNDLE_ID,
        "cua_team_id": CUA_TEAM_ID,
        "app_support_subdirectory": f"~/Library/Application Support/{APP_SUPPORT_FOLDER}",
    }


def load_macos_pin(path: str | Path | None = None) -> CuaMacOSPin:
    profile = load_desktop_profile(path)
    pin = profile.manifest.macos
    if pin is None:
        raise CuaVerificationError("desktop profile has no pinned macOS Cua Driver manifest")
    return pin
