"""Operator session orchestration, local control socket and runtime wiring.

This module is the single place that connects the trusted operator surface to
the ticket-11 runtime:

* stable private paths via passwd (never ambient ``HOME``);
* one shared ``StopController`` + ``PermitAuthority`` for driver, controller
  and local approval surface;
* actual ``runtime.run`` with ``RuntimePorts`` and the real scoped Chromium
  orders and Toolkit workspace lanes;
* crash recovery before accepting a new task, session-lease exclusion and
  safe status/report persistence;
* a bounded, peer-UID-checked owner-only Unix socket for stop and minimal
  status only, plus a foreground-TTY Ctrl+C watchdog.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import os
import select
import signal
import socket
import stat
import struct
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..contracts.ports import RegisteredSpec
from ..contracts.types import Scope, new_uuid4, strict_json_loads
from ..drivers.browser import BrowserDriver, normalize_origin, parse_origin
from ..drivers.tools import Toolkit, WorkspaceDescriptor, load_tools_profile
from ..knowledge import (
    ExplicitSkillCommand,
    Grant,
    KnowledgeError,
    KnowledgeRegistry,
    SkillRuntimeContext,
    local_operator,
)
from ..runtime import (
    RuntimePorts,
    acquire_session_lock,
    recover_with_report,
)
from ..runtime import run as runtime_run
from ..runtime.lease import SessionLease, SessionLeaseError, SessionLockedError
from ..safety.permit import PermitAuthority
from ..safety.stop import StopController, StopReason
from ..state import Journal, KeychainError, SystemKeychain
from .approval import OperatorApprovalSurface
from .config import (
    DEFAULT_ACCOUNT,
    EXIT_BLOCKED,
    EXIT_FAILURE,
    EXIT_VERIFIED,
    MAX_SENSITIVE_INPUT_BYTES,
    PROVIDER_API_KEY_ID,
    OperatorBlockedError,
    OperatorError,
    OperatorPaths,
    OperatorProfile,
    OperatorStorageError,
    OperatorUsageError,
    WorkerIntent,
    ensure_operator_dirs,
    ensure_private_dir,
    escape_terminal_text,
    resolve_operator_paths,
    resolve_profile,
    resolve_skill_or_learned,
    sanitize_json_value,
)
from .status import (
    TERMINAL_LABELS,
    assert_foreground_tty,
    exit_code_for_status,
    status_state_for,
    write_run_artifacts,
)

__all__ = [
    "LocalControlClient",
    "LocalControlError",
    "OperatorControlServer",
    "OperatorSession",
    "SessionOutcome",
    "control_request",
    "run_operator",
    "run_worker_intent",
]


class _SkillContractRegistry:
    """Contract registry entry allowing a reviewed skill in planner proposals."""

    def __init__(self, skill_name: str) -> None:
        self.skill_name = skill_name
        self._spec = RegisteredSpec(id=skill_name, params=())

    def get_operation(self, operation_id: str) -> RegisteredSpec | None:
        del operation_id
        return None

    def get_skill(self, skill_id: str) -> RegisteredSpec | None:
        return self._spec if skill_id == self.skill_name else None

    def get_reader(self, reader_id: str) -> RegisteredSpec | None:
        del reader_id
        return None

    def has_field(self, field_id: str) -> bool:
        del field_id
        return False


class LocalControlError(OperatorError):
    code = "local_control_unavailable"


# ---------------------------------------------------------------------------
# Owner-only local Unix socket: stop and minimal status only
# ---------------------------------------------------------------------------


def _control_dir_ok(paths: OperatorPaths) -> None:
    ensure_private_dir(paths.runtime_dir, label="runtime directory")


def _validate_socket_path(path: Path) -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise LocalControlError(
            "local control socket is unavailable",
            remediation="start an operator task in this terminal, then retry status/stop",
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode):
        raise LocalControlError(
            "local control path is not a Unix socket",
            remediation="remove the stale unsafe control path and start a new task",
        )
    if info.st_uid != os.geteuid():
        raise LocalControlError("local control socket is not owned by the current user")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise LocalControlError(
            "local control socket permissions must be 0600",
            remediation=f"run: chmod 600 {path}",
        )
    parent = path.parent
    parent_info = os.lstat(parent)
    if (
        stat.S_ISLNK(parent_info.st_mode)
        or not stat.S_ISDIR(parent_info.st_mode)
        or parent_info.st_uid != os.geteuid()
        or stat.S_IMODE(parent_info.st_mode) != 0o700
    ):
        raise LocalControlError(
            "local control directory must be an owner-only 0700 real directory",
            remediation=f"run: chmod 700 {parent}",
        )
    return info


class LocalControlClient:
    """Thin client for the owner-only stop/status socket."""

    def __init__(self, paths: OperatorPaths, *, timeout_s: float = 1.5) -> None:
        self.paths = paths
        self.timeout_s = float(timeout_s)

    def request(self, command: str) -> dict[str, Any]:
        if command not in ("stop", "status"):
            raise LocalControlError("unsupported local control command")
        _validate_socket_path(self.paths.stop_socket)
        payload = (
            json.dumps({"v": 1, "command": command}, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            )
            + b"\n"
        )
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout_s)
        try:
            sock.connect(str(self.paths.stop_socket))
            sock.sendall(payload)
            data = bytearray()
            while len(data) <= 4096:
                chunk = sock.recv(1024)
                if not chunk:
                    break
                data.extend(chunk)
                if b"\n" in chunk:
                    break
            if len(data) > 4096:
                raise LocalControlError("local status response exceeded the measurement bound")
        except LocalControlError:
            raise
        except (OSError, TimeoutError) as exc:
            raise LocalControlError(
                "local control command could not be delivered",
                remediation="confirm an operator run is active in another terminal",
            ) from exc
        finally:
            sock.close()
        line = bytes(data).split(b"\n", 1)[0]
        if not line:
            raise LocalControlError("local control socket returned an empty response")
        try:
            decoded = json.loads(line.decode("utf-8", "strict"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LocalControlError("local control response was not valid JSON") from exc
        if not isinstance(decoded, dict) or decoded.get("v") != 1:
            raise LocalControlError("local control response had an invalid shape")
        return decoded


def control_request(
    paths: OperatorPaths, command: str, *, timeout_s: float = 1.5
) -> dict[str, Any]:
    return LocalControlClient(paths, timeout_s=timeout_s).request(command)


class _ManagedSigint:
    """Compact foreground-TTY Ctrl+C self-pipe handler (main thread only)."""

    def __init__(self, controller: StopController, *, input_fd: int = 0) -> None:
        self.controller = controller
        self.input_fd = input_fd
        self._read_fd: int | None = None
        self._write_fd: int | None = None
        self._previous: Any = None
        self._installed = False
        self._thread: threading.Thread | None = None
        self._closed = False

    def start(self) -> None:
        try:
            if not os.isatty(self.input_fd) or os.tcgetpgrp(self.input_fd) != os.getpgrp():
                raise OperatorUsageError(
                    "managed operator runs require a foreground TTY",
                    remediation="run from an interactive terminal; Ctrl+C and approvals need a foreground TTY",
                )
        except OperatorUsageError:
            raise
        except (OSError, ValueError) as exc:
            raise OperatorUsageError("foreground TTY could not be verified") from exc
        if threading.current_thread() is not threading.main_thread():
            raise OperatorUsageError("managed Ctrl+C watcher requires the main thread")
        read_fd, write_fd = os.pipe()
        os.set_blocking(read_fd, False)
        os.set_blocking(write_fd, False)
        self._read_fd = read_fd
        self._write_fd = write_fd

        def _handler(_signum: int, _frame: Any) -> None:
            fd = self._write_fd
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.write(fd, b"i")

        self._previous = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _handler)
        self._installed = True

        def _loop() -> None:
            read = self._read_fd
            if read is None:
                return
            while not self._closed:
                try:
                    ready, _, _ = select.select([read], [], [], 0.1)
                except (OSError, ValueError):
                    return
                if not ready:
                    continue
                try:
                    data = os.read(read, 32)
                except OSError:
                    return
                if data:
                    self.controller.trip(StopReason.CTRL_C)
                    return

        thread = threading.Thread(target=_loop, name="deskagent-operator-sigint", daemon=True)
        self._thread = thread
        thread.start()

    def close(self) -> None:
        self._closed = True
        if self._installed:
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGINT, self._previous)
            self._installed = False
        for fd in (self._read_fd, self._write_fd):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        self._read_fd = None
        self._write_fd = None
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)


class OperatorControlServer:
    """Bounded peer-UID-checked local socket for stop and minimal status only."""

    MAX_MESSAGE_BYTES = 1024
    MAX_RESPONSE_BYTES = 4096

    def __init__(
        self,
        paths: OperatorPaths,
        controller: StopController,
        *,
        status_provider: Callable[[], Mapping[str, Any]],
        install_sigint: bool = True,
        input_fd: int = 0,
    ) -> None:
        self.paths = paths
        self.controller = controller
        self.status_provider = status_provider
        self.install_sigint = install_sigint
        self.input_fd = input_fd
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._sigint = _ManagedSigint(controller, input_fd=input_fd) if install_sigint else None
        self._stop_event = threading.Event()
        self._started = False
        self._socket_inode: tuple[int, int] | None = None
        self._lock = threading.Lock()
        self._peer_uid_override: Callable[[socket.socket], int | None] | None = None
        self.status_requests = 0
        self.stop_requests = 0
        self.rejected_requests = 0

    def _peer_uid(self, conn: socket.socket) -> int | None:
        if self._peer_uid_override is not None:
            return self._peer_uid_override(conn)
        try:
            if sys.platform == "linux":
                raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                _pid, uid, _gid = struct.unpack("3i", raw)
                return int(uid)
            elif sys.platform == "darwin":
                # LOCAL_PEERCRED returns struct xucred: version, uid, ngroups, ...
                raw = conn.getsockopt(0, 1, 16)
                _version, uid = struct.unpack_from("II", raw, 0)
                return int(uid)
            else:
                return None
        except OSError:
            return None

    def _prepare_socket(self) -> None:
        _control_dir_ok(self.paths)
        path = self.paths.stop_socket
        if os.path.lexists(path):
            try:
                info = os.lstat(path)
            except OSError as exc:
                raise OperatorStorageError(
                    "local control socket path cannot be inspected",
                    remediation=f"inspect or remove {path}",
                ) from exc
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISSOCK(info.st_mode):
                raise OperatorStorageError(
                    "local control socket path is occupied by a non-socket file",
                    remediation=f"remove the unsafe file {path} and retry",
                )
            if info.st_uid != os.geteuid():
                raise OperatorStorageError(
                    "stale local control socket is not owned by the current user",
                    remediation=f"inspect {path}",
                )
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.settimeout(0.2)
            try:
                probe.connect(str(path))
            except OSError:
                with contextlib.suppress(OSError):
                    path.unlink()
            else:
                raise OperatorBlockedError(
                    "another operator task already owns the local control socket",
                    remediation="wait for it to finish or request deskagent stop",
                )
            finally:
                probe.close()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            server.bind(str(path))
            os.chmod(path, 0o600)
            server.listen(4)
            server.settimeout(0.1)
        except OSError as exc:
            server.close()
            raise OperatorStorageError(
                "local control socket could not be created",
                remediation=f"verify permissions on {self.paths.runtime_dir}",
            ) from exc
        info = os.lstat(path)
        self._socket_inode = (info.st_dev, info.st_ino)
        self._socket = server

    def start(self) -> None:
        if self._started:
            return
        self._prepare_socket()
        if self._sigint is not None:
            try:
                self._sigint.start()
            except BaseException:
                self._close_socket()
                raise
        self._stop_event.clear()
        self._started = True
        thread = threading.Thread(
            target=self._serve_loop, name="deskagent-operator-control", daemon=True
        )
        self._thread = thread
        thread.start()

    def _close_socket(self) -> None:
        server = self._socket
        self._socket = None
        if server is not None:
            with contextlib.suppress(OSError):
                server.close()
        path = self.paths.stop_socket
        if self._socket_inode is not None:
            try:
                info = os.lstat(path)
                if (info.st_dev, info.st_ino) == self._socket_inode and stat.S_ISSOCK(info.st_mode):
                    path.unlink()
            except OSError:
                pass
            self._socket_inode = None

    def close(self) -> None:
        self._stop_event.set()
        self._started = False
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        self._close_socket()
        if self._sigint is not None:
            self._sigint.close()

    def _write_response(self, conn: socket.socket, payload: Mapping[str, Any]) -> None:
        encoded = (
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
        ).encode("utf-8")
        if len(encoded) > self.MAX_RESPONSE_BYTES:
            encoded = b'{"v":1,"ok":false,"error":"response_too_large"}\n'
        with contextlib.suppress(OSError):
            conn.sendall(encoded)

    def _reject(self, conn: socket.socket, error: str) -> None:
        with self._lock:
            self.rejected_requests += 1
        self._write_response(conn, {"v": 1, "ok": False, "error": error})

    def _handle_connection(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(0.5)
            uid = self._peer_uid(conn)
            if uid is None or uid != os.geteuid():
                self._reject(conn, "unauthorized_peer")
                return
            data = bytearray()
            while b"\n" not in data:
                chunk = conn.recv(self.MAX_MESSAGE_BYTES + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > self.MAX_MESSAGE_BYTES:
                    self._reject(conn, "message_too_large")
                    return
            line = bytes(data).split(b"\n", 1)[0]
            if not line:
                self._reject(conn, "empty_message")
                return
            try:
                parsed = strict_json_loads(line)
            except Exception:
                self._reject(conn, "malformed_message")
                return
            if not isinstance(parsed, dict):
                self._reject(conn, "malformed_message")
                return
            if set(parsed) - {"v", "command"}:
                self._reject(conn, "unknown_field")
                return
            if parsed.get("v") != 1 or type(parsed.get("v")) is not int:
                self._reject(conn, "unsupported_version")
                return
            command = parsed.get("command")
            if command == "stop":
                # Fence first: latch/fence the controller before any response.
                self.controller.trip(StopReason.STOP_COMMAND)
                with self._lock:
                    self.stop_requests += 1
                self._write_response(
                    conn,
                    {
                        "v": 1,
                        "ok": True,
                        "command": "stop",
                        "stopped": True,
                        "reason": "stop_command",
                        "epoch": self.controller.epoch,
                        "fence_ns": self.controller.fence_ns,
                    },
                )
                return
            if command == "status":
                snapshot = self.status_provider()
                safe_snapshot = {
                    "state": escape_terminal_text(snapshot.get("state", "running"), max_length=64),
                    "status": escape_terminal_text(
                        snapshot.get("status", "RUNNING"), max_length=32
                    ),
                    "profile": escape_terminal_text(snapshot.get("profile", ""), max_length=64),
                    "run_id": escape_terminal_text(snapshot.get("run_id", ""), max_length=128),
                    "epoch": self.controller.epoch,
                    "pid": os.getpid(),
                    "active": not self.controller.stopped,
                    "stopped": self.controller.stopped,
                }
                with self._lock:
                    self.status_requests += 1
                self._write_response(
                    conn, {"v": 1, "ok": True, "command": "status", "status": safe_snapshot}
                )
                return
            self._reject(conn, "unsupported_command")
        except (OSError, TimeoutError):
            self._reject(conn, "io_error")
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    def _serve_loop(self) -> None:
        while not self._stop_event.is_set():
            server = self._socket
            if server is None:
                return
            try:
                conn, _address = server.accept()
            except TimeoutError:
                continue
            except OSError:
                if self._stop_event.is_set():
                    return
                continue
            self._handle_connection(conn)


# ---------------------------------------------------------------------------
# Credential adapters (never log or persist secrets)
# ---------------------------------------------------------------------------


def _load_operator_api_key(keychain: Any) -> str | None:
    """Resolve the single Anthropic credential lazily; never logs or returns errors with secrets."""
    try:
        from ..planner import load_api_key
    except Exception:
        return None
    try:
        value = load_api_key(credential_store=keychain)
    except Exception:
        return None
    return value if isinstance(value, str) and value else None


class _StaticKeychain:
    """In-memory single-secret Keychain adapter for one planner instance."""

    def __init__(self, key: str) -> None:
        self._key = key

    def get(self, name: str) -> bytes | None:
        if name != PROVIDER_API_KEY_ID:
            return None
        return self._key.encode("utf-8")

    def set(self, name: str, value: bytes) -> None:
        del name, value
        raise KeychainError("operator does not write provider credentials implicitly")


class HostBridgeKeychain:
    """Read a provider credential released by the signed host on the private C frame."""

    def __init__(self, bridge: Any, *, timeout_s: float = 2.0) -> None:
        self.bridge = bridge
        self.timeout_s = float(timeout_s)

    def get(self, name: str) -> bytes | None:
        if name != PROVIDER_API_KEY_ID:
            # Journal digest key is not stored by the host KeyStore path; the
            # journal degrades to no cross-run comparison without touching secrets.
            return None
        try:
            answer = self.bridge.call(
                "request_credential", {"key_id": name}, timeout_s=self.timeout_s
            )
            if not isinstance(answer, Mapping) or answer.get("ok") is not True:
                return None
            raw = self.bridge.read_control_credential(timeout_s=self.timeout_s)
            if not isinstance(raw, (bytes, bytearray)) or not raw:
                return None
            if len(raw) > 8192:
                return None
            parsed = strict_json_loads(bytes(raw))
            if not isinstance(parsed, Mapping) or set(parsed) != {"key_id", "value"}:
                return None
            if parsed.get("key_id") != name:
                return None
            value = parsed.get("value")
            if not isinstance(value, str) or not value:
                return None
            return value.encode("utf-8")
        except Exception:
            return None

    def set(self, name: str, value: bytes) -> None:
        del name, value
        raise KeychainError("host-managed credential store is read-only to the worker")


# ---------------------------------------------------------------------------
# Session outcome and orchestration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionOutcome:
    status: str
    exit_code: int
    reason: str
    run_id: str
    profile: str
    scope_id: str
    payload: dict[str, Any]
    issues: tuple[dict[str, Any], ...] = ()
    local_ack: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.payload)


def _validate_origin_argument(raw: str | None) -> tuple[str, str]:
    remediation = "use the reviewed loopback origin http://127.0.0.1:<port> with no path, query, fragment or credentials"
    if not isinstance(raw, str) or not raw.strip():
        raise OperatorUsageError(
            "orders profile requires an explicit reviewed 127.0.0.1:<port> origin",
            remediation=remediation,
        )
    text = raw.strip()
    try:
        parsed = parse_origin(text)
        split = urlsplit(text)
    except ValueError as exc:
        raise OperatorUsageError(
            "origin is not a valid http origin",
            remediation=remediation,
        ) from exc
    if (
        parsed.scheme != "http"
        or parsed.host != "127.0.0.1"
        or split.hostname != "127.0.0.1"
        or split.port is None
        or split.username is not None
        or split.password is not None
        or split.path not in ("", "/")
        or split.query
        or split.fragment
    ):
        raise OperatorUsageError(
            "orders profile accepts only the reviewed 127.0.0.1:<port> loopback HTTP origin",
            remediation=remediation,
        )
    normalized = parsed.normalized()
    # Ensure parse_origin round-trips before any scope persistence.
    if normalize_origin(normalized) != normalized:
        raise OperatorUsageError("origin normalization failed", remediation=remediation)
    return normalized, parsed.host


def _prepare_workspace_root(raw: str | None, paths: OperatorPaths) -> Path:
    path = paths.workspace_root if raw is None else Path(raw)
    if not path.is_absolute() or ".." in path.parts or "\x00" in str(path):
        raise OperatorUsageError(
            "workspace path must be an absolute path without parent traversal",
            remediation="pass --workspace /absolute/owner-only/directory",
        )
    if path.is_symlink():
        raise OperatorBlockedError(
            "workspace root must not be a symlink",
            remediation="choose a real owner-only directory for the workspace",
        )
    try:
        root_resolved = paths.root.resolve(strict=False)
        ws_resolved = path.resolve(strict=False)
        if root_resolved == ws_resolved or root_resolved in ws_resolved.parents:
            raise OperatorUsageError(
                "workspace root must be outside the private state directory",
                remediation="choose a separate owner-only workspace directory",
            )
    except OSError:
        pass
    for candidate in (path, path / "drafts"):
        if os.path.lexists(candidate):
            info = os.lstat(candidate)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                raise OperatorBlockedError(
                    "workspace paths must be real directories (no symlinks)",
                    remediation=f"replace {candidate} with a real owner-only directory",
                )
            if info.st_uid != os.geteuid():
                raise OperatorBlockedError(
                    "workspace directory is not owned by the current user",
                    remediation=f"chown the directory to your account: {candidate}",
                )
            if stat.S_IMODE(info.st_mode) & 0o022:
                raise OperatorBlockedError(
                    "workspace directory must not be group/world writable",
                    remediation=f"run: chmod 700 {candidate}",
                )
        else:
            try:
                candidate.mkdir(mode=0o700, parents=candidate is not path)
                os.chmod(candidate, 0o700)
            except OSError as exc:
                raise OperatorStorageError(
                    "workspace directory could not be created",
                    remediation=f"create owner-only directories at {path} and {path / 'drafts'}",
                ) from exc
    return path


class OperatorSession:
    """One trusted operator session for a named profile/skill."""

    def __init__(
        self,
        paths: OperatorPaths | None = None,
        *,
        profile_name: str | None = None,
        skill_name: str | None = None,
        account: str = DEFAULT_ACCOUNT,
        workspace: str | None = None,
        origin: str | None = None,
        headless: bool = False,
        mode: str = "tty",
        bridge: Any | None = None,
        probe: Any | None = None,
        notify_host: Callable[[str, Mapping[str, Any]], None] | None = None,
        planner: Any | None = None,
        planner_factory: Callable[..., Any] | None = None,
        keychain: Any | None = None,
        input_fd: int = 0,
        output: Any | None = None,
        require_foreground_tty: bool = True,
        install_sigint: bool = True,
        control_socket: bool = True,
        approval_timeout_ns: int = 30_000_000_000,
        hard_wall_ns: int = 600_000_000_000,
        status_callback: Callable[[dict[str, Any]], None] | None = None,
        capture: Any | None = None,
        capture_tags: tuple[str, ...] = (),
    ) -> None:
        self.paths = paths if paths is not None else resolve_operator_paths()
        self.capture = capture
        self.capture_tags = tuple(str(tag) for tag in capture_tags)
        self.learned_skill = False
        if skill_name is not None:
            profile, resolved_skill, learned = resolve_skill_or_learned(skill_name)
            if profile_name is not None:
                expected_profile = resolve_profile(profile_name)
                if profile_name != expected_profile.id:
                    raise OperatorUsageError("profile and skill do not match")
                if expected_profile.id != profile.id:
                    raise OperatorUsageError("profile and skill do not match")
            self.explicit_skill: str | None = resolved_skill
            self.learned_skill = learned
        else:
            profile = resolve_profile(profile_name or "")
            self.explicit_skill = None
        self.profile: OperatorProfile = profile
        self.account = account.strip() if isinstance(account, str) else ""
        if not self.account or len(self.account.encode("utf-8")) > 128:
            raise OperatorUsageError("account must be non-empty text up to 128 bytes")
        self.workspace: str | None = None
        self.origin: str | None = None
        self.origin_host: str | None = None
        if profile.requires_workspace:
            if origin is not None:
                raise OperatorUsageError("--origin is not valid for the workspace profile")
            if not isinstance(account, str):
                raise OperatorUsageError("account must be text")
            # Absolute/lexical validation only; directory creation happens after
            # the explicit operator trust confirmation in CLI/worker.
            candidate = Path(workspace) if workspace is not None else self.paths.workspace_root
            if not candidate.is_absolute() or ".." in candidate.parts or "\x00" in str(candidate):
                raise OperatorUsageError(
                    "workspace path must be absolute without '..'",
                    remediation="pass --workspace /absolute/owner-only/directory",
                )
            self.workspace = str(candidate)
        elif profile.requires_origin:
            if workspace is not None:
                raise OperatorUsageError("--workspace is not valid for the orders profile")
            self.origin, self.origin_host = _validate_origin_argument(origin)
        if mode not in ("tty", "mac"):
            raise OperatorUsageError("operator approval mode must be tty or mac")
        if mode == "mac" and bridge is None:
            raise OperatorUsageError("mac approval mode requires the signed host bridge")
        self.mode = mode
        self.bridge = bridge
        self.probe = probe
        self.notify_host = notify_host
        self.planner = planner
        self.planner_factory = planner_factory
        if keychain is None:
            if mode == "mac" and bridge is not None:
                keychain = HostBridgeKeychain(bridge)
            else:
                keychain = SystemKeychain()
        self.keychain = keychain
        self.headless = bool(headless)
        self.input_fd = input_fd
        self.output = output if output is not None else sys.stderr
        self.require_foreground_tty = bool(require_foreground_tty)
        self.install_sigint = bool(install_sigint)
        self.control_socket = bool(control_socket)
        self.approval_timeout_ns = int(approval_timeout_ns)
        self.hard_wall_ns = int(hard_wall_ns)
        self.status_callback = status_callback
        self._status_lock = threading.Lock()
        self._current_status: dict[str, Any] = {
            "state": "idle",
            "status": "IDLE",
            "profile": self.profile.id,
            "run_id": "",
            "reason": "",
        }
        self._last_emitted_state: str | None = None
        self._write_lock = threading.Lock()
        self.controller: StopController | None = None
        self.authority: PermitAuthority | None = None
        self._pending_stop_reason: str | None = None
        self.approval_surface: OperatorApprovalSurface | None = None
        self.control_server: OperatorControlServer | None = None
        self.scope: Scope | None = None

    # -- UI/status helpers ------------------------------------------------
    def _write_line(self, text: str) -> None:
        with self._write_lock:
            try:
                output = self.output
                if isinstance(output, int):
                    os.write(output, (text + "\n").encode("utf-8", "replace"))
                else:
                    output.write(text + "\n")
                    flush = getattr(output, "flush", None)
                    if callable(flush):
                        flush()
            except (OSError, ValueError):
                pass

    def _emit_state(
        self,
        state: str,
        *,
        status: str | None = None,
        detail: str | None = None,
    ) -> None:
        with self._status_lock:
            self._current_status["state"] = state
            if status is not None:
                self._current_status["status"] = status
            if detail is not None:
                self._current_status["reason"] = detail
            snapshot = dict(self._current_status)
        changed = state != self._last_emitted_state
        self._last_emitted_state = state
        if changed:
            line = f"[deskagent] {state}"
            if detail:
                line += f" ({escape_terminal_text(detail, max_length=120)})"
            self._write_line(line)
        if self.notify_host is not None:
            with contextlib.suppress(Exception):
                self.notify_host(
                    "event",
                    {
                        "type": "session_status",
                        "state": escape_terminal_text(state, max_length=64),
                        "status": escape_terminal_text(status or state, max_length=32),
                        "profile": self.profile.id,
                        "run_id": escape_terminal_text(self._current_status.get("run_id", "")),
                        "reason": escape_terminal_text(
                            detail or self._current_status.get("reason", ""), max_length=128
                        ),
                    },
                )
        if self.status_callback is not None:
            with contextlib.suppress(Exception):
                self.status_callback(snapshot)

    def _approval_state_callback(self, state: str) -> None:
        self._emit_state(state)

    def control_status_snapshot(self) -> dict[str, Any]:
        with self._status_lock:
            return dict(self._current_status)

    async def _checkpoint(self, name: str) -> None:
        state: str | None = None
        if name in ("recover", "checks", "observe"):
            state = "observing"
        elif name == "planner":
            state = "planning"
        elif name == "skill":
            state = "running"
        elif name == "approval_requested":
            state = "waiting_for_confirmation"
        elif name in ("approval_returned", "recheck"):
            state = "running"
        elif name in ("verify_start", "verify_poll"):
            state = "verifying"
        elif name in ("issuing", "dispatch_start", "dispatch_returned", "ack"):
            state = "running"
        elif name in (
            "validate_step",
            "prepare",
            "resolved",
            "classified",
            "fresh_read",
            "prepared",
        ):
            with self._status_lock:
                current = str(self._current_status.get("state", ""))
            state = "running" if current == "running" else "planning"
        if state is not None:
            self._emit_state(state)

    def stop(self, reason: str = "stop_command") -> None:
        """Fence the active controller immediately (callable from any thread)."""
        self._pending_stop_reason = reason
        controller = self.controller
        if controller is None:
            return
        normalized = StopReason.coerce(reason)
        controller.trip(normalized)

    # -- trusted inputs / pre-run summary ---------------------------------
    def trust_summary_lines(self, *, slots: Mapping[str, str]) -> list[str]:
        """Explicit context-specific scope/egress preview before any dispatch."""
        spec = self.profile

        def clean(value: Any, *, limit: int = 400) -> str:
            return escape_terminal_text(value, max_length=limit)

        slot_descriptions: list[str] = []
        origins: list[str] = []
        for slot_spec in spec.slots:
            origin = (
                "trusted_read" if spec.id == "workspace" and slot_spec.name == "body" else "user"
            )
            origins.append(origin)
            slot_descriptions.append(
                f"{clean(slot_spec.name, limit=64)} [text, origin={clean(origin, limit=32)}]"
            )
        lines = [
            f"Profile: {clean(spec.id, limit=64)} — {clean(spec.title, limit=160)}",
            f"Policy: {clean(spec.policy_id, limit=64)}   Lane: {clean(spec.lane, limit=32)}",
            f"Account: {clean(self.account, limit=128)}",
            "Scope: " + clean(spec.scope_summary, limit=300),
        ]
        if self.workspace is not None:
            lines.append("Workspace root: " + clean(self.workspace, limit=512))
        if self.origin is not None:
            lines.append("Loopback origin: " + clean(self.origin, limit=256))
        lines.append("Expected verified outcome: " + clean(spec.outcome_summary, limit=300))
        lines.append(
            "Allowed operations: " + ", ".join(clean(item, limit=64) for item in spec.operations)
        )
        lines.append("Reviewed profile egress summary: " + clean(spec.leaving_device, limit=500))
        if self.explicit_skill is not None:
            lines.extend(
                [
                    "Execution path: trusted local reviewed skill "
                    + clean(self.explicit_skill, limit=128)
                    + " (local-only, zero cloud calls)",
                    "Cloud egress: NONE — local-only execution. Orders searches use loopback HTTP.",
                    "Data leaving the device to cloud: none.",
                    "Slot fields/content used locally only (values hidden; never sent off device): "
                    + "; ".join(slot_descriptions),
                    "Goal: used locally only (value hidden).",
                ]
            )
        else:
            slot_egress = "; ".join(
                f"{desc} -> secret-masked value up to 1024 chars may leave"
                for desc in slot_descriptions
            )
            lines.extend(
                [
                    "Execution path: natural-language planner — named cloud provider: "
                    "Anthropic Claude Haiku 5.5 (model claude-haiku-5-5) via the fixed standard "
                    "Anthropic API; one cached planner; no alternate provider.",
                    "Cloud egress: named Anthropic Claude Haiku 5.5 planner (claude-haiku-5-5).",
                    "Data potentially leaving the device to the named cloud planner:",
                    "  - trusted goal text (secret-masked and truncated up to 2048 chars)",
                    "  - task metadata (task/profile/scope ids, deadline) and trusted check metadata "
                    "(reader, subject, field, operation, expected slot name; no values)",
                    "  - slot fields/content: " + slot_egress,
                    "  - redacted safe observation: allowlisted safe fields and visible control "
                    "roles/labels/bounds only; no raw DOM, hidden/sensitive controls, secrets or "
                    "raw images (a masked image only if explicitly prepared)",
                    "  - allowed operation ids, compatible reviewed skill ids/descriptions, recent "
                    "receipt/verdict/focus/provenance metadata",
                ]
            )
        lines.append(
            "Inputs (values hidden): "
            + ", ".join(
                f"{clean(name, limit=64)}={len(value.encode('utf-8'))}B"
                for name, value in sorted(slots.items())
            )
        )
        lines.append("Sensitive goal and slot values are hidden and not displayed.")
        return lines

    # -- lifecycle --------------------------------------------------------
    async def run(self, *, goal: str, slots: Mapping[str, str]) -> SessionOutcome:
        # Validate inputs and build task shape before any side effects.
        if (
            not isinstance(goal, str)
            or not goal.strip()
            or len(goal.encode("utf-8")) > MAX_SENSITIVE_INPUT_BYTES
        ):
            raise OperatorUsageError("goal must be non-empty trusted input up to 4096 bytes")
        for slot_key, slot_value in slots.items():
            if not isinstance(slot_key, str) or not isinstance(slot_value, str):
                raise OperatorUsageError("trusted slot inputs must be text")
        if self.mode == "tty" and self.require_foreground_tty:
            assert_foreground_tty(self.input_fd)
        if sys.platform == "darwin" and self.mode != "mac" and self.require_foreground_tty:
            raise OperatorBlockedError(
                "macOS tasks must be launched and approved by the signed DeskAgent host",
                remediation="open DeskAgent.app, choose Run Task…; the CLI on macOS may only stop/status/review/purge",
            )
        ensure_operator_dirs(self.paths)
        lease: SessionLease | None = None
        journal: Journal | None = None
        knowledge: KnowledgeRegistry | None = None
        driver: Any = None
        planner: Any = None
        control: OperatorControlServer | None = None
        controller: StopController | None = None
        surface: OperatorApprovalSurface | None = None
        scope: Scope | None = None
        learning_store: Any | None = None
        effective_skill: str | None = self.explicit_skill
        run_id = new_uuid4()
        profile_id = self.profile.id
        try:
            lease = acquire_session_lock(self.paths.lock_path, owner="operator")
        except SessionLockedError:
            return self._synthetic_outcome(
                "BLOCKED",
                "session_locked",
                run_id="",
                remediation="another operator worker owns the session; wait or run: deskagent stop",
            )
        except SessionLeaseError:
            return self._synthetic_outcome(
                "FAILED",
                "session_lock_unavailable",
                run_id="",
                remediation="repair private state directory permissions and retry",
            )
        try:
            controller = StopController()
            authority = PermitAuthority(controller)
            self.controller = controller
            self.authority = authority
            pending_stop = self._pending_stop_reason
            if pending_stop is not None:
                controller.trip(StopReason.coerce(pending_stop))
            try:
                scope = self._resolve_scope()
            except OperatorError:
                raise
            except Exception as exc:
                raise OperatorStorageError(
                    "scope could not be persisted in the private scope store",
                    remediation="check private state permissions and the scopes.json file",
                ) from exc
            self.scope = scope
            try:
                journal = Journal(
                    data_dir=self.paths.root,
                    keychain=self.keychain,
                    allowed_roots=tuple(scope.roots),
                    privacy_hardening=True,
                )
            except Exception as exc:
                raise OperatorStorageError(
                    "private journal could not be opened",
                    remediation="check state root ownership/mode 0700 and journal permissions 0600",
                ) from exc

            recovery = recover_with_report(scope, journal=journal, lease=lease, stop=controller)
            if recovery.issues:
                issues = [issue.to_dict() for issue in recovery.issues]
                recovery_report = {
                    "run_id": "",
                    "task_id": "",
                    "status": "NEEDS_REVIEW",
                    "reason": "unresolved_receipts",
                    "issues": issues,
                    "outstanding_actions": [
                        item["action_id"]
                        for item in issues
                        if isinstance(item.get("action_id"), str)
                    ],
                    "verdicts": [],
                    "estimated_cost_micro_usd": 0,
                    "confirmed_cost_micro_usd": 0,
                    "cost_micro_usd": 0,
                    "profile": profile_id,
                    "scope_id": scope.id,
                }
                self._emit_state(
                    "needs_review", status="NEEDS_REVIEW", detail="unresolved receipts"
                )
                snapshot = write_run_artifacts(
                    self.paths,
                    report=recovery_report,
                    profile=profile_id,
                    scope_id=scope.id,
                    issues=issues,
                )
                outcome = self._outcome_from_report(
                    recovery_report, status="NEEDS_REVIEW", issues=issues, local_ack={}
                )
                del snapshot
                return outcome

            task = self._build_task(scope, goal=goal, slots=slots)
            with self._status_lock:
                self._current_status["run_id"] = run_id
            self._emit_state("observing", status="RUNNING")

            knowledge = KnowledgeRegistry(knowledge_root=self.paths.knowledge_root)
            from .learning import startup_enforced_store

            learning_store, restart_actions = startup_enforced_store(self.paths, knowledge, scope)
            for action in restart_actions:
                self._write_line(
                    "[deskagent] learning startup enforcement: "
                    f"{escape_terminal_text(action.name, max_length=64)} "
                    f"{escape_terminal_text(action.reason, max_length=64)}"
                )

            # Credential presence is checked before launching a hard driver for
            # the natural-language path.  No key => local skills/diagnostics only.
            key: str | None = None
            if (
                self.explicit_skill is None
                and self.planner is None
                and self.planner_factory is None
            ):
                key = _load_operator_api_key(self.keychain)
                if key is None:
                    return self._credential_blocked(profile_id, scope.id, run_id)

            driver, _registry = self._build_driver(controller, authority, journal, run_id)
            if self.learned_skill and self.explicit_skill is not None:
                app = self.explicit_skill.split(".", 1)[0]
                try:
                    active_learned = knowledge.active(scope, app, self.explicit_skill)
                except KnowledgeError as exc:
                    raise OperatorBlockedError(
                        "learned skill is disabled or quarantined for this scope",
                        remediation="run deskagent learn candidates/rollback and review before use",
                    ) from exc
                if active_learned is None:
                    raise OperatorBlockedError(
                        "learned skill is not active for this scope",
                        remediation="review and approve a READY candidate with deskagent learn approve",
                    )
                effective_skill = active_learned.name
            else:
                self._ensure_builtin(knowledge, scope, driver.registry)
                effective_skill = (
                    self.profile.skill_name if self.explicit_skill is not None else None
                )
            skill_runtime_name = effective_skill or self.profile.skill_name
            runtime = self._skill_runtime(scope, task.allow, skill_name=skill_runtime_name)
            explicit = (
                ExplicitSkillCommand(
                    task_id=task.id, scope_id=scope.id, skill_name=skill_runtime_name
                )
                if effective_skill is not None
                else None
            )

            if self.planner is not None:
                planner = self.planner
            elif self.planner_factory is not None or self.explicit_skill is not None:
                planner = None  # created by controller factory or explicit local skill
            else:
                assert key is not None
                from ..planner import AnthropicPlanner

                planner = AnthropicPlanner(
                    run_id=run_id,
                    journal=journal,
                    credential_store=_StaticKeychain(key),
                    controller=controller,
                    epoch=controller.epoch,
                )

            surface = OperatorApprovalSurface(
                controller,
                authority,
                mode=self.mode,
                input_fd=self.input_fd,
                output=self.output,
                bridge=self.bridge,
                notify_host=self.notify_host,
                status_callback=self._approval_state_callback,
                require_foreground_tty=self.require_foreground_tty,
            )
            self.approval_surface = surface
            if self.control_socket:
                control = OperatorControlServer(
                    self.paths,
                    controller,
                    status_provider=self.control_status_snapshot,
                    install_sigint=(self.install_sigint and self.mode != "mac"),
                    input_fd=self.input_fd,
                )
                self.control_server = control
                control.start()

            def grant_provider(_task: Any, _observation: Any) -> Grant:
                return Grant(
                    profile=task.profile,
                    account_scope=scope.account,
                    policy_revision=1,
                )

            def profile_check(candidate_task: Any) -> bool:
                return str(getattr(candidate_task, "profile", "")) == self.profile.task_profile

            def capabilities_check(_task: Any, _scope: Scope, primary: Any) -> bool:
                del primary
                return not bool(getattr(driver, "closed", False))

            ports = RuntimePorts(
                scope=scope,
                driver=driver,
                registry=_SkillContractRegistry(skill_runtime_name),
                journal=journal,
                planner=planner,
                planner_factory=self.planner_factory,
                knowledge=knowledge,
                skill_runtime=runtime,
                explicit_skill=explicit,
                controller=controller,
                authority=authority,
                approval_provider=surface.request_approval,
                confirmation_provider=surface.request_confirmation,
                grant_provider=grant_provider,
                profile_check=profile_check,
                capabilities_check=capabilities_check,
                lease=lease,
                run_id=run_id,
                capture=self.capture,
                capture_tags=self.capture_tags,
                checkpoint=self._checkpoint,
                approval_timeout_ns=self.approval_timeout_ns,
                hard_wall_ns=self.hard_wall_ns,
            )
            run_report = await runtime_run(task, ports, controller)
            self._handle_learned_failure(
                run_report,
                store=learning_store,
                knowledge=knowledge,
                scope=scope,
                skill_name=effective_skill,
            )
            report_dict = run_report.to_dict()
            report_dict["profile"] = profile_id
            report_dict["scope_id"] = scope.id
            status_value = run_report.status.value
            snap = write_run_artifacts(
                self.paths,
                report=report_dict,
                profile=profile_id,
                scope_id=scope.id,
                issues=[issue.to_dict() for issue in run_report.issues] or None,
            )
            del snap
            final_state = status_state_for(status_value)
            self._emit_state(
                final_state,
                status=status_value,
                detail=escape_terminal_text(run_report.reason, max_length=128),
            )
            return self._outcome_from_report(
                report_dict,
                status=status_value,
                issues=[issue.to_dict() for issue in run_report.issues],
                local_ack=surface.metrics(),
            )
        except OperatorError as exc:
            payload = exc.to_dict()
            payload["v"] = 1
            payload["status"] = "BLOCKED" if exc.exit_code == EXIT_BLOCKED else "FAILED"
            payload["state"] = "blocked" if exc.exit_code == EXIT_BLOCKED else "failed"
            payload["run_id"] = ""
            payload["profile"] = profile_id
            payload["scope_id"] = scope.id if scope is not None else ""
            payload["exit_code"] = exc.exit_code
            with contextlib.suppress(Exception):
                write_run_artifacts(
                    self.paths,
                    report={
                        "run_id": "",
                        "task_id": "",
                        "status": payload["status"],
                        "reason": exc.reason,
                        "profile": profile_id,
                        "scope_id": payload["scope_id"],
                        "error": exc.code,
                        "remediation": exc.remediation,
                        "verdicts": [],
                        "outstanding_actions": [],
                    },
                    profile=profile_id,
                    scope_id=payload["scope_id"],
                )
            self._emit_state(payload["state"], status=payload["status"], detail=exc.reason)
            return SessionOutcome(
                status=payload["status"],
                exit_code=exc.exit_code,
                reason=exc.reason,
                run_id="",
                profile=profile_id,
                scope_id=payload["scope_id"],
                payload=sanitize_json_value(payload),
            )
        except Exception as exc:
            if os.environ.get("DESKAGENT_DEBUG_TRACEBACK") == "1":
                import traceback

                traceback.print_exc()
            reason = f"operator_failure:{type(exc).__name__}"
            payload = {
                "v": 1,
                "ok": False,
                "status": "FAILED",
                "state": "failed",
                "reason": reason,
                "exit_code": EXIT_FAILURE,
                "run_id": run_id,
                "profile": profile_id,
                "scope_id": scope.id if scope is not None else "",
                "remediation": "check private state permissions and run deskagent doctor",
            }
            with contextlib.suppress(Exception):
                write_run_artifacts(
                    self.paths,
                    report={
                        "run_id": run_id,
                        "task_id": "",
                        "status": "FAILED",
                        "reason": reason,
                        "profile": profile_id,
                        "scope_id": payload["scope_id"],
                        "verdicts": [],
                        "outstanding_actions": [],
                    },
                    profile=profile_id,
                    scope_id=payload["scope_id"],
                )
            self._emit_state("failed", status="FAILED", detail=reason)
            return SessionOutcome(
                status="FAILED",
                exit_code=EXIT_FAILURE,
                reason=reason,
                run_id=run_id,
                profile=profile_id,
                scope_id=str(payload["scope_id"]),
                payload=sanitize_json_value(payload),
            )
        finally:
            if self.control_server is not None:
                with contextlib.suppress(Exception):
                    self.control_server.close()
                self.control_server = None
            control = None
            if planner is not None and planner is not self.planner:
                closer = getattr(planner, "aclose", None)
                if callable(closer):
                    with contextlib.suppress(Exception):
                        result = closer()
                        if asyncio.iscoroutine(result):
                            await result
            if driver is not None:
                closer = getattr(driver, "close", None)
                if callable(closer):
                    with contextlib.suppress(Exception):
                        maybe = closer()
                        if asyncio.iscoroutine(maybe):
                            await maybe
            if learning_store is not None:
                with contextlib.suppress(Exception):
                    learning_store.close()
            if knowledge is not None:
                with contextlib.suppress(Exception):
                    knowledge.close()
            if journal is not None:
                with contextlib.suppress(Exception):
                    journal.close()
            if surface is not None:
                self.approval_surface = surface
            if lease is not None:
                with contextlib.suppress(Exception):
                    lease.release()
            self.controller = None
            self.authority = None

    def _handle_learned_failure(
        self,
        report: Any,
        *,
        store: Any | None,
        knowledge: KnowledgeRegistry,
        scope: Scope,
        skill_name: str | None,
    ) -> None:
        if not self.learned_skill or skill_name is None or store is None:
            return
        status = str(
            getattr(getattr(report, "status", None), "value", getattr(report, "status", ""))
        )
        if status == "VERIFIED" or status == "CANCELLED":
            return
        reason = str(getattr(report, "reason", "") or "")
        try:
            from types import SimpleNamespace

            from ..learning.rollback import (
                notify_failed_verification,
                revoke_active_digest,
            )

            result = SimpleNamespace(
                status=status,
                diagnostic=SimpleNamespace(reason=reason or "verification_failed"),
                skill_name=skill_name,
            )
            notice = notify_failed_verification(
                result,
                store=store,
                registry=knowledge,
                scope=scope,
                name=skill_name,
            )
            if (
                notice is None
                and status in ("FAILED", "NEEDS_REVIEW")
                and int(getattr(report, "dispatches", 0) or 0) > 0
            ):
                notice = revoke_active_digest(
                    store,
                    knowledge,
                    scope,
                    skill_name,
                    reason="verification_failed",
                    runtime_guard=knowledge.new_runtime_guard(scope),
                )
            if notice is not None:
                self._write_line(
                    "[deskagent] learned skill revoked pending operator reconciliation: "
                    f"{escape_terminal_text(skill_name, max_length=64)}"
                )
        except Exception:
            pass

    def _resolve_scope(self) -> Scope:
        from .config import ScopeStore

        roots = [self.workspace] if self.workspace is not None else []
        origins = [self.origin] if self.origin is not None else []
        store = ScopeStore(self.paths.scopes_file)
        return store.load_or_create(
            profile=self.profile.id,
            account=self.account,
            roots=roots,
            origins=origins,
            windows=[],
            policy_rev=1,
        )

    def _build_task(self, scope: Scope, *, goal: str, slots: Mapping[str, str]) -> Any:
        from .config import build_task

        return build_task(self.profile, scope, goal=goal, slots=slots)

    def _build_driver(
        self,
        controller: StopController,
        authority: PermitAuthority,
        journal: Journal,
        run_id: str,
    ) -> tuple[Any, Any]:
        if self.profile.id == "workspace":
            assert self.workspace is not None
            root = _prepare_workspace_root(self.workspace, self.paths)
            descriptor = WorkspaceDescriptor(
                id="operator-workspace",
                root=root,
                draft_dir="drafts",
            )
            profile = load_tools_profile().isolated_demo(
                workspaces=[descriptor],
                profile_name="operator-workspace",
            )
            toolkit = Toolkit(
                profile,
                controller=controller,
                authority=authority,
                journal=journal,
                run_id=run_id,
            )
            return toolkit, toolkit.registry
        assert self.origin is not None
        driver = BrowserDriver.for_orders(
            headless=self.headless,
            start_url=self.origin.rstrip("/") + "/",
            controller=controller,
            authority=authority,
            run_id=run_id,
        )
        return driver, driver.registry

    def _ensure_builtin(self, knowledge: KnowledgeRegistry, scope: Scope, registry: Any) -> None:
        skill = self.profile.skill_name
        app = skill.split(".", 1)[0]
        try:
            active = knowledge.active(scope, app, skill)
        except KnowledgeError as exc:
            raise OperatorBlockedError(
                "reviewed skill bundle is disabled or quarantined",
                remediation="inspect the private knowledge store; do not bypass quarantine",
            ) from exc
        if active is not None:
            return
        try:
            knowledge.install_builtin(
                skill,
                scope=scope,
                operator=local_operator(),
                activate=True,
                contract_registry=registry,
            )
        except KnowledgeError as exc:
            raise OperatorBlockedError(
                "reviewed built-in skill could not be installed for this scope",
                remediation="verify profiles and skills resources are intact and state storage is writable",
            ) from exc

    def _skill_runtime(
        self, scope: Scope, allow: Sequence[str], *, skill_name: str | None = None
    ) -> SkillRuntimeContext:
        skill = skill_name or self.profile.skill_name
        if self.profile.id == "orders":
            return SkillRuntimeContext(
                scope=scope,
                profile_version="orders.search@1",
                locale="en-US",
                origin=self.origin,
                grant=Grant(
                    profile="orders.search",
                    account_scope=scope.account,
                    allowed_operations=frozenset(set(allow) | {skill}),
                    allowed_skills=frozenset({skill}),
                ),
                now_utc=lambda: datetime.datetime.now(datetime.UTC),
            )
        return SkillRuntimeContext(
            scope=scope,
            profile_version="workspace.draft@1",
            locale="en-US",
            bundle_id="deskagent.workspace.fixture",
            grant=Grant(
                profile="workspace.draft",
                account_scope=scope.account,
                allowed_operations=frozenset(set(allow) | {skill}),
                allowed_skills=frozenset({skill}),
            ),
            now_utc=lambda: datetime.datetime.now(datetime.UTC),
        )

    # -- outcome helpers --------------------------------------------------
    def _outcome_from_report(
        self,
        report: dict[str, Any],
        *,
        status: str,
        issues: list[dict[str, Any]] | None = None,
        local_ack: Mapping[str, Any] | None = None,
    ) -> SessionOutcome:
        exit_code = exit_code_for_status(status)
        payload = dict(report)
        payload["v"] = 1
        payload["ok"] = exit_code == EXIT_VERIFIED
        payload["status"] = status
        payload["state"] = status_state_for(status)
        payload["label"] = TERMINAL_LABELS.get(status, "failed")
        payload["exit_code"] = exit_code
        payload.setdefault("profile", self.profile.id)
        if issues is not None:
            payload["issues"] = issues
        if local_ack is not None:
            payload["local_ack"] = dict(local_ack)
        safe_payload = sanitize_json_value(payload)
        if not isinstance(safe_payload, dict):
            safe_payload = {"v": 1, "status": status, "exit_code": exit_code}
        return SessionOutcome(
            status=status,
            exit_code=exit_code,
            reason=str(report.get("reason", "")),
            run_id=str(report.get("run_id", "")),
            profile=self.profile.id,
            scope_id=str(report.get("scope_id", "")),
            payload=safe_payload,
            issues=tuple(issues or ()),
            local_ack=dict(local_ack or {}),
        )

    def _synthetic_outcome(
        self,
        status: str,
        reason: str,
        *,
        run_id: str,
        remediation: str | None = None,
    ) -> SessionOutcome:
        exit_code = exit_code_for_status(status)
        payload = {
            "v": 1,
            "ok": exit_code == EXIT_VERIFIED,
            "status": status,
            "state": status_state_for(status),
            "label": TERMINAL_LABELS.get(status, "failed"),
            "reason": reason,
            "exit_code": exit_code,
            "run_id": run_id,
            "task_id": "",
            "profile": self.profile.id,
            "scope_id": self.scope.id if self.scope is not None else "",
            "remediation": remediation,
            "verdicts": [],
            "outstanding_actions": [],
            "estimated_cost_micro_usd": 0,
            "confirmed_cost_micro_usd": 0,
            "cost_micro_usd": 0,
        }
        self._emit_state(status_state_for(status), status=status, detail=reason)
        return SessionOutcome(
            status=status,
            exit_code=exit_code,
            reason=reason,
            run_id=run_id,
            profile=self.profile.id,
            scope_id=str(payload["scope_id"]),
            payload=sanitize_json_value(payload),
        )

    def _credential_blocked(self, profile: str, scope_id: str, run_id: str) -> SessionOutcome:
        reason = "provider_credentials_unavailable"
        payload = {
            "v": 1,
            "ok": False,
            "status": "BLOCKED",
            "state": "blocked",
            "label": "blocked",
            "reason": reason,
            "exit_code": EXIT_BLOCKED,
            "run_id": "",
            "task_id": "",
            "profile": profile,
            "scope_id": scope_id,
            "remediation": (
                "configure the single Anthropic provider credential in the local credential store "
                "(or ANTHROPIC_API_KEY for development) for natural-language planning; "
                "authorized local skills and diagnostics work without a provider key"
            ),
            "verdicts": [],
            "outstanding_actions": [],
            "estimated_cost_micro_usd": 0,
            "confirmed_cost_micro_usd": 0,
            "cost_micro_usd": 0,
        }
        with contextlib.suppress(Exception):
            write_run_artifacts(
                self.paths,
                report={
                    "run_id": "",
                    "task_id": "",
                    "status": "BLOCKED",
                    "reason": reason,
                    "profile": profile,
                    "scope_id": scope_id,
                    "verdicts": [],
                    "outstanding_actions": [],
                    "remediation": payload["remediation"],
                },
                profile=profile,
                scope_id=scope_id,
            )
        self._emit_state("blocked", status="BLOCKED", detail=reason)
        return SessionOutcome(
            status="BLOCKED",
            exit_code=EXIT_BLOCKED,
            reason=reason,
            run_id="",
            profile=profile,
            scope_id=scope_id,
            payload=sanitize_json_value(payload),
        )

    def _notify_terminal(self, report: Mapping[str, Any], status: str, exit_code: int) -> None:
        if self.notify_host is None:
            return
        event = {
            "type": "run_complete",
            "status": status,
            "state": status_state_for(status),
            "reason": escape_terminal_text(report.get("reason", ""), max_length=128),
            "run_id": escape_terminal_text(report.get("run_id", ""), max_length=128),
            "profile": self.profile.id,
            "exit_code": exit_code,
            "completed_checks": [
                escape_terminal_text(verdict.get("check_id", ""), max_length=64)
                for verdict in report.get("verdicts", [])
                if isinstance(verdict, Mapping)
                and str(verdict.get("state", "")).lower() in ("pass", "passes")
            ],
            "outstanding_actions": [
                escape_terminal_text(item, max_length=64)
                for item in report.get("outstanding_actions", [])
                if isinstance(item, str)
            ],
            "estimated_cost_micro_usd": report.get("estimated_cost_micro_usd", 0),
            "confirmed_cost_micro_usd": report.get("confirmed_cost_micro_usd", 0),
        }
        raw_remaining = report.get("remaining_goal")
        if raw_remaining is not None:
            try:
                from ..knowledge.compile import RemainingGoal

                event["remaining_goal"] = RemainingGoal.from_dict(raw_remaining).to_dict()
            except Exception:
                pass
        with contextlib.suppress(Exception):
            self.notify_host("event", event)


async def run_operator(
    session: OperatorSession, *, goal: str, slots: Mapping[str, str]
) -> SessionOutcome:
    return await session.run(goal=goal, slots=slots)


async def run_worker_intent(
    intent: WorkerIntent,
    *,
    bridge: Any,
    probe: Any,
    status_callback: Callable[[dict[str, Any]], None] | None = None,
    paths: OperatorPaths | None = None,
) -> SessionOutcome:
    """Run one trusted host-supplied intent inside the bundled macOS worker."""
    resolved = paths if paths is not None else resolve_operator_paths()

    def notify(kind: str, body: Mapping[str, Any]) -> None:
        bridge.notify(kind, dict(body))

    session = OperatorSession(
        resolved,
        skill_name=intent.explicit_skill,
        profile_name=None if intent.explicit_skill is not None else intent.profile,
        account=intent.account,
        workspace=intent.workspace,
        origin=intent.origin,
        headless=intent.headless,
        mode="mac",
        bridge=bridge,
        probe=probe,
        notify_host=notify,
        status_callback=status_callback,
        input_fd=0,
        require_foreground_tty=False,
        install_sigint=False,
        control_socket=True,
    )
    return await session.run(goal=intent.goal, slots=intent.slots)
