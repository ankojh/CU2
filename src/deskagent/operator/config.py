"""Operator configuration, trusted local input and stable account paths.

The operator layer is the trusted local edge of the desktop agent: it maps a
small allowlisted set of named profiles to reviewed policy/scope/task
definitions, resolves private state paths from the account database rather
than ambient ``HOME``, stores scopes durably, and sanitizes everything that is
rendered to a terminal or written to a status file.

Importing this module opens no socket, database, credential store or display.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import pwd
import re
import stat
import struct
import sys
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts.types import (
    Check,
    CheckOp,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    Task,
    is_opaque_id,
    new_uuid4,
    strict_json_loads,
)

__all__ = [
    "DEFAULT_ACCOUNT",
    "DEFAULT_WORKSPACE_NAME",
    "EXIT_BLOCKED",
    "EXIT_CANCELLED",
    "EXIT_FAILURE",
    "EXIT_INVALID",
    "EXIT_NEEDS_REVIEW",
    "EXIT_VERIFIED",
    "OPERATOR_PROFILES",
    "PROFILE_NAMES",
    "PROVIDER_API_KEY_ID",
    "SKILL_NAMES",
    "OperatorBlockedError",
    "OperatorError",
    "OperatorPaths",
    "OperatorProfile",
    "OperatorStorageError",
    "OperatorUsageError",
    "PrivateFile",
    "ScopeStore",
    "WorkerIntent",
    "build_task",
    "escape_terminal_text",
    "mask_display_text",
    "open_trusted_terminal_output",
    "parse_worker_intent",
    "resolve_operator_paths",
    "resolve_profile",
    "resolve_skill",
    "resolve_skill_or_learned",
    "safe_identifier",
    "sanitize_json_value",
    "stable_account_home",
    "terminal_identity",
    "write_terminal_fd",
]

EXIT_VERIFIED = 0
EXIT_INVALID = 2
EXIT_BLOCKED = 3
EXIT_NEEDS_REVIEW = 4
EXIT_FAILURE = 5
EXIT_CANCELLED = 130

DEFAULT_ACCOUNT = "operator-local"
PROVIDER_API_KEY_ID = "deskagent.anthropic.api_key.v1"
DEFAULT_WORKSPACE_NAME = "DeskAgentWorkspace"
MAX_SENSITIVE_INPUT_BYTES = 4096
MAX_TERMINAL_TEXT = 512

_BIDI_AND_FORMAT = frozenset(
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
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SCOPE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_UUID4_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


class OperatorError(Exception):
    """Base operator-facing error with a safe reason, remediation and exit code."""

    exit_code: int = EXIT_FAILURE
    code: str = "operator_error"

    def __init__(
        self,
        reason: str,
        *,
        remediation: str | None = None,
        exit_code: int | None = None,
        code: str | None = None,
    ) -> None:
        self.reason = reason
        self.remediation = remediation
        if exit_code is not None:
            self.exit_code = exit_code
        if code is not None:
            self.code = code
        super().__init__(reason)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": self.code,
            "reason": self.reason,
            "remediation": self.remediation,
            "exit_code": self.exit_code,
        }


class OperatorUsageError(OperatorError):
    """Invalid invocation or unsupported/changed trusted input."""

    exit_code = EXIT_INVALID
    code = "invalid_invocation"


class OperatorBlockedError(OperatorError):
    """Operation refused by policy, capability or explicit operator gate."""

    exit_code = EXIT_BLOCKED
    code = "blocked"


class OperatorStorageError(OperatorBlockedError):
    """Private operator storage is missing, unsafe or unwritable."""

    code = "storage_blocked"


# ---------------------------------------------------------------------------
# Terminal and JSON sanitization
# ---------------------------------------------------------------------------


def escape_terminal_text(value: Any, *, max_length: int = MAX_TERMINAL_TEXT) -> str:
    """Escape terminal control sequences and bidi/format characters for display."""
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    pieces: list[str] = []
    used = 0
    for char in text:
        code = ord(char)
        if char == "\n":
            escaped = "\\n"
        elif char == "\r":
            escaped = "\\r"
        elif char == "\t":
            escaped = "\\t"
        elif char == "\x1b":
            escaped = "\\x1b"
        elif code < 0x20 or code == 0x7F:
            escaped = f"\\x{code:02x}"
        elif 0x80 <= code <= 0x9F or code in _BIDI_AND_FORMAT or not char.isprintable():
            escaped = f"\\u{code:04x}"
        else:
            escaped = char
        if used + len(escaped) > max_length:
            pieces.append("...")
            break
        pieces.append(escaped)
        used += len(escaped)
    return "".join(pieces) if pieces else "—"


def safe_identifier(value: Any, *, max_length: int = 128) -> str:
    """Return a spoof-resistant terminal-safe identifier."""
    escaped = escape_terminal_text(value, max_length=max_length)
    # Bidi/control characters are already visible escapes; replace remaining
    # whitespace or punctuation outside the reviewed identifier alphabet.
    if escaped and escaped != "—":
        if not _SAFE_IDENT_RE.fullmatch(escaped):
            escaped = "".join(ch if ch.isalnum() or ch in "_.:-" else "?" for ch in escaped)
        if not escaped or not escaped[0].isalnum():
            escaped = "?"
    return escaped or "?"


def mask_display_text(value: Any, *, max_length: int = MAX_TERMINAL_TEXT) -> str:
    """Mask local secret spans/patterns and escape terminal controls."""
    from ..safety.redact import mask_text

    try:
        masked = mask_text(value if isinstance(value, str) else str(value))
    except Exception:
        masked = "[masked]"
    return escape_terminal_text(masked, max_length=max_length)


def sanitize_json_value(value: Any, *, depth: int = 0) -> Any:
    """Make arbitrary diagnostics safe for JSON/terminal output."""
    if depth > 8:
        return "[truncated]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if isinstance(value, str):
        return escape_terminal_text(value, max_length=1024)
    if isinstance(value, Mapping):
        return {
            safe_identifier(str(key), max_length=64): sanitize_json_value(item, depth=depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_json_value(item, depth=depth + 1) for item in value[:256]]
    return escape_terminal_text(value)


# ---------------------------------------------------------------------------
# Stable account paths and private storage
# ---------------------------------------------------------------------------


def stable_account_home() -> Path:
    """Resolve the account home from passwd, never ambient HOME."""
    try:
        entry = pwd.getpwuid(os.geteuid())
        home = entry.pw_dir
        if isinstance(home, str) and home and Path(home).is_absolute():
            return Path(home)
    except (KeyError, OSError, AttributeError):
        pass
    return Path.home()


def _reject_unsafe_path(path: Path, *, label: str) -> None:
    raw = str(path)
    if not raw or "\x00" in raw or ".." in path.parts:
        raise OperatorStorageError(
            f"{label} path is invalid",
            remediation="use an absolute path without parent traversal",
        )
    if not path.is_absolute():
        raise OperatorStorageError(
            f"{label} path must be absolute",
            remediation="provide an absolute private account path",
        )


def is_tty_fd(fd: int) -> bool:
    try:
        return type(fd) is int and fd >= 0 and os.isatty(fd)
    except (OSError, ValueError):
        return False


def terminal_identity(fd: int) -> tuple[Any, ...] | None:
    """Resolve the concrete terminal device, including /dev/tty on Linux."""
    try:
        if os.uname().sysname.lower() == "linux":
            raw = fcntl.ioctl(fd, 0x80045432, b"\0\0\0\0")
            (device,) = struct.unpack("I", raw)
            return ("linux-tty-device", int(device))
        info = os.fstat(fd)
        if not stat.S_ISCHR(info.st_mode):
            return None
        return ("char-device", int(info.st_dev), int(info.st_rdev))
    except (OSError, ValueError, struct.error):
        return None


def _same_terminal(first: int, second: int) -> bool:
    if not is_tty_fd(first) or not is_tty_fd(second):
        return False
    a = terminal_identity(first)
    b = terminal_identity(second)
    return a is not None and b is not None and a == b


def write_terminal_fd(fd: int, text: str) -> bool:
    """Write all bytes to a trusted terminal fd, failing closed on any error."""
    data = text.encode("utf-8", "replace")
    view = memoryview(data)
    while view:
        try:
            written = os.write(fd, view)
        except (OSError, ValueError):
            return False
        if written <= 0:
            return False
        view = view[written:]
    return True


def open_trusted_terminal_output(
    input_fd: int,
    output: Any,
) -> tuple[int, bool]:
    """Return a display fd on the same terminal as *input_fd*.

    Redirected stderr/files/pipes are never used for trusted prompts, previews,
    approval details or challenges.  When *output* is not a TTY (or is a TTY
    for a different terminal), the controlling terminal ``/dev/tty`` is opened
    and must identify as the same device as the foreground input.  Otherwise
    this fails closed before any prompt or action.
    """
    candidate: int | None = None
    if isinstance(output, int):
        candidate = output
    else:
        fileno = getattr(output, "fileno", None)
        if callable(fileno):
            with contextlib.suppress(Exception):
                value = fileno()
                if isinstance(value, int) and value >= 0:
                    candidate = value
    if candidate is not None and is_tty_fd(candidate):
        if not _same_terminal(input_fd, candidate):
            raise OperatorBlockedError(
                "trusted output terminal differs from the foreground input terminal",
                remediation="run from one foreground terminal; redirected or secondary output is refused",
            )
        return candidate, False
    flags = os.O_WRONLY | getattr(os, "O_NOCTTY", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        tty_fd = os.open("/dev/tty", flags)
    except OSError as exc:
        raise OperatorBlockedError(
            "trusted foreground terminal output is unavailable (stderr/output is not a TTY)",
            remediation="run from a foreground terminal; redirected stderr cannot display trusted prompts or previews",
        ) from exc
    try:
        if not is_tty_fd(tty_fd) or not _same_terminal(input_fd, tty_fd):
            raise OperatorBlockedError(
                "controlling terminal differs from the foreground input terminal",
                remediation="run from one foreground terminal; redirected or secondary output is refused",
            )
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(tty_fd)
        raise
    return tty_fd, True


@dataclass(frozen=True)
class OperatorPaths:
    """Stable owner-only paths shared by CLI and macOS worker launches."""

    root: Path
    home: Path
    journal_dir: Path
    knowledge_root: Path
    runtime_dir: Path
    stop_socket: Path
    status_file: Path
    last_run_file: Path
    runs_dir: Path
    scopes_file: Path
    lock_path: Path

    @property
    def journal_path(self) -> Path:
        return self.journal_dir / "journal.sqlite3"

    @property
    def learning_root(self) -> Path:
        return self.root / "learning"

    @property
    def workspace_root(self) -> Path:
        return self.home / DEFAULT_WORKSPACE_NAME

    def as_dict(self) -> dict[str, str]:
        return {
            "root": str(self.root),
            "journal_dir": str(self.journal_dir),
            "knowledge_root": str(self.knowledge_root),
            "runtime_dir": str(self.runtime_dir),
            "stop_socket": str(self.stop_socket),
            "status_file": str(self.status_file),
            "last_run_file": str(self.last_run_file),
            "runs_dir": str(self.runs_dir),
            "scopes_file": str(self.scopes_file),
            "lock_path": str(self.lock_path),
            "workspace_root": str(self.workspace_root),
            "learning_root": str(self.learning_root),
        }


def resolve_operator_paths(state_root: str | Path | None = None) -> OperatorPaths:
    """Resolve stable private paths from passwd; DESKAGENT_STATE_ROOT isolates tests."""
    home = stable_account_home()
    override: str | Path | None = state_root
    if override is None:
        env_override = os.environ.get("DESKAGENT_STATE_ROOT")
        if env_override:
            override = env_override
    if override is not None:
        raw = Path(override)
        if not raw.is_absolute():
            raise OperatorStorageError(
                "state root override must be absolute",
                remediation="set DESKAGENT_STATE_ROOT to an absolute owner-only directory",
            )
        _reject_unsafe_path(raw, label="state root")
        root = raw
    elif sys.platform == "darwin":
        root = home / "Library" / "Application Support" / "DeskAgent"
    else:
        root = home / ".local" / "state" / "deskagent"
    runtime = root / "run"
    return OperatorPaths(
        root=root,
        home=home,
        journal_dir=root,
        knowledge_root=root / "knowledge",
        runtime_dir=runtime,
        stop_socket=runtime / "control.sock",
        status_file=runtime / "status.json",
        last_run_file=runtime / "last-run.json",
        runs_dir=runtime / "runs",
        scopes_file=root / "scopes.json",
        lock_path=root / "session.lock",
    )


def _validate_dir(path: Path, *, label: str, exact_mode: bool = True) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise OperatorStorageError(
            f"{label} does not exist",
            remediation=f"create {path} with owner-only permissions 0700",
        ) from exc
    except OSError as exc:
        raise OperatorStorageError(
            f"{label} cannot be inspected",
            remediation=f"check ownership and permissions of {path}",
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise OperatorStorageError(
            f"{label} must be a real directory (no symlink)",
            remediation=f"replace {path} with a real owner-only directory",
        )
    if info.st_uid != os.geteuid():
        raise OperatorStorageError(
            f"{label} is not owned by the current user",
            remediation=f"chown the directory to your account: {path}",
        )
    mode = stat.S_IMODE(info.st_mode)
    if exact_mode and mode != 0o700:
        raise OperatorStorageError(
            f"{label} permissions are {oct(mode)}; expected 0700",
            remediation=f"run: chmod 700 {path}",
        )
    if mode & 0o022:
        raise OperatorStorageError(
            f"{label} must not be group or world writable",
            remediation=f"run: chmod 700 {path}",
        )


def ensure_private_dir(path: Path, *, label: str) -> None:
    """Create or verify an owner-only 0700 directory without following symlinks."""
    _reject_unsafe_path(path, label=label)
    if os.path.lexists(path):
        _validate_dir(path, label=label)
        return
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(path, 0o700)
    except OSError as exc:
        raise OperatorStorageError(
            f"{label} could not be created",
            remediation=f"create an owner-only directory at {path}",
        ) from exc
    _validate_dir(path, label=label)


def ensure_operator_dirs(paths: OperatorPaths) -> None:
    """Create and verify all private operator directories (0700)."""
    for path, label in (
        (paths.root, "state root"),
        (paths.knowledge_root, "knowledge root"),
        (paths.runtime_dir, "runtime directory"),
        (paths.runs_dir, "run report directory"),
    ):
        ensure_private_dir(path, label=label)


@dataclass(frozen=True)
class PrivateFile:
    path: Path
    mode: int


def ensure_private_file(path: Path, *, mode: int = 0o600) -> None:
    """Create/validate an owner-only regular file without symlinks or hard links."""
    _reject_unsafe_path(path, label="private file")
    if os.path.lexists(path):
        validate_private_file(path, mode=mode)
        return
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, mode)
    except OSError as exc:
        raise OperatorStorageError(
            "private file could not be created",
            remediation=f"verify write access to {path.parent}",
        ) from exc
    try:
        os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
    validate_private_file(path, mode=mode)


def validate_private_file(path: Path, *, mode: int = 0o600) -> None:
    _reject_unsafe_path(path, label="private file")
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise OperatorStorageError(
            "private file does not exist",
            remediation=f"recreate {path} with mode {oct(mode)}",
        ) from exc
    except OSError as exc:
        raise OperatorStorageError(
            "private file cannot be inspected",
            remediation=f"check ownership and permissions of {path}",
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise OperatorStorageError(
            "private file must be a regular file (no symlink)",
            remediation=f"replace {path} with a regular owner-only file",
        )
    if info.st_uid != os.geteuid():
        raise OperatorStorageError(
            "private file is not owned by the current user",
            remediation=f"chown the file to your account: {path}",
        )
    if info.st_nlink != 1:
        raise OperatorStorageError(
            "private file must not have extra hard links",
            remediation=f"replace {path} with a single-link file",
        )
    actual = stat.S_IMODE(info.st_mode)
    if actual != mode:
        raise OperatorStorageError(
            f"private file permissions are {oct(actual)}; expected {oct(mode)}",
            remediation=f"run: chmod {mode:o} {path}",
        )


def write_private_json(path: Path, payload: Any, *, mode: int = 0o600) -> None:
    """Atomically replace a private JSON file with owner-only permissions."""
    ensure_private_dir(path.parent, label="private data directory")
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    encoded += "\n"
    fd: int | None = None
    temp_path: Path | None = None
    try:
        fd, raw_temp = tempfile.mkstemp(prefix=".deskagent-", suffix=".tmp", dir=str(path.parent))
        temp_path = Path(raw_temp)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = None
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
        validate_private_file(path, mode=mode)
        dir_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            with contextlib.suppress(OSError):
                os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        raise OperatorStorageError(
            "private state could not be recorded",
            remediation=f"check ownership, permissions and free space for {path.parent}",
        ) from exc
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        if temp_path is not None:
            with contextlib.suppress(OSError):
                temp_path.unlink()


def read_private_json(path: Path, *, mode: int = 0o600) -> Any:
    validate_private_file(path, mode=mode)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise OperatorStorageError(
            "private state could not be read",
            remediation=f"verify read permissions on {path}",
        ) from exc
    if len(data) > 512 * 1024:
        raise OperatorStorageError(
            "private state file is unexpectedly large",
            remediation=f"review or remove the unsafe file {path}",
        )
    try:
        return strict_json_loads(data)
    except Exception as exc:
        raise OperatorStorageError(
            "private state file is corrupted",
            remediation=f"remove or restore the private state file {path}",
        ) from exc


class ScopeStore:
    """Durable mapping from canonical scope definitions to stable UUIDv4 scopes."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _load(self) -> dict[str, str]:
        if not os.path.lexists(self.path):
            return {}
        raw = read_private_json(self.path)
        if not isinstance(raw, Mapping) or raw.get("v") != 1:
            raise OperatorStorageError(
                "scope store has an invalid format",
                remediation=f"repair or remove the private scope file {self.path}",
            )
        entries = raw.get("scopes")
        if not isinstance(entries, Mapping):
            raise OperatorStorageError(
                "scope store has an invalid layout",
                remediation=f"repair or remove the private scope file {self.path}",
            )
        scopes: dict[str, str] = {}
        for key, value in entries.items():
            if (
                not isinstance(key, str)
                or not isinstance(value, str)
                or re.fullmatch(r"[0-9a-f]{64}", key) is None
                or _UUID4_RE.fullmatch(value) is None
            ):
                raise OperatorStorageError(
                    "scope store contains an invalid entry",
                    remediation=f"repair or remove the private scope file {self.path}",
                )
            scopes[key] = value
        return scopes

    def load_or_create(
        self,
        *,
        profile: str,
        account: str,
        roots: Sequence[str],
        origins: Sequence[str],
        windows: Sequence[str] = (),
        policy_rev: int = 1,
    ) -> Scope:
        if not is_opaque_id(profile):
            raise OperatorUsageError("profile name is not a safe identifier")
        if not isinstance(account, str) or not account.strip() or len(account.encode()) > 128:
            raise OperatorUsageError("account must be non-empty text up to 128 bytes")
        if any(ord(ch) < 32 for ch in account):
            raise OperatorUsageError("account must not contain control characters")
        spec = {
            "v": 1,
            "profile": profile,
            "account": account,
            "roots": list(roots),
            "origins": list(origins),
            "windows": list(windows),
            "policy_rev": policy_rev,
        }
        key = hashlib.sha256(
            json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        scopes = self._load()
        scope_id = scopes.get(key)
        if scope_id is None:
            scope_id = new_uuid4()
            scopes[key] = scope_id
            write_private_json(self.path, {"v": 1, "scopes": scopes})
        return Scope(
            v=1,
            id=scope_id,
            account=account,
            roots=list(roots),
            origins=list(origins),
            windows=list(windows),
            policy_rev=policy_rev,
        )


# ---------------------------------------------------------------------------
# Named allowlisted operator profiles
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotPrompt:
    name: str
    label: str
    prompt: str
    hidden: bool = True
    max_bytes: int = MAX_SENSITIVE_INPUT_BYTES


@dataclass(frozen=True)
class OperatorProfile:
    id: str
    policy_id: str
    lane: str
    task_profile: str
    skill_name: str
    title: str
    scope_summary: str
    outcome_summary: str
    operations: tuple[str, ...]
    leaving_device: str
    slots: tuple[SlotPrompt, ...]
    allowed_checks: tuple[str, ...]
    requires_origin: bool = False
    requires_workspace: bool = False

    @property
    def allow_operations(self) -> tuple[str, ...]:
        return self.operations


OPERATOR_PROFILES: dict[str, OperatorProfile] = {
    "orders": OperatorProfile(
        id="orders",
        policy_id="orders",
        lane="browser",
        task_profile="orders.search",
        skill_name="orders.search",
        title="Reviewed loopback orders search",
        scope_summary=(
            "Browser lane pinned to the reviewed orders profile and one explicit loopback "
            "HTTP origin; no other origin, file, clipboard or desktop surface is in scope."
        ),
        outcome_summary=(
            "Independent orders_search_reader read-back proves the visible query and results "
            "match the trusted query slot."
        ),
        operations=("orders.search", "orders.select"),
        leaving_device=(
            "Local orders searches send the query to the loopback service only. "
            "Natural-language planning sends the trusted goal (secret-masked up to 2048 chars), "
            "task and trusted-check metadata, allowlisted slot field values after secret masking "
            "(text values up to 1024 chars, including query), redacted safe observation fields, "
            "allowed operation/skill ids and recent receipt/verdict/focus/provenance metadata to "
            "the named Anthropic Claude Haiku 5.5 planner (claude-haiku-5-5) only; no raw DOM, "
            "hidden or sensitive controls, raw images, files or secrets leave the device."
        ),
        slots=(
            SlotPrompt(
                name="query",
                label="Order search query",
                prompt="Enter order query (input hidden): ",
                hidden=True,
            ),
        ),
        allowed_checks=("orders_search_reader:query",),
        requires_origin=True,
    ),
    "workspace": OperatorProfile(
        id="workspace",
        policy_id="tools",
        lane="tool",
        task_profile="workspace.draft",
        skill_name="workspace.create_draft",
        title="Reviewed scoped workspace draft",
        scope_summary=(
            "Workspace/tool lane pinned to one explicit owner-only workspace root and its "
            "draft directory; file operations cannot escape the root or overwrite files."
        ),
        outcome_summary=(
            "Independent workspace_reader read-back proves the exact draft content and "
            "create-only destination."
        ),
        operations=("workspace.create_draft", "workspace.read_text"),
        leaving_device=(
            "Local reviewed skills make zero provider/network calls (local-only) and no file "
            "content leaves the device. Natural-language planning sends the trusted goal "
            "(secret-masked up to 2048 chars), task and trusted-check metadata, allowlisted slot "
            "field values after secret masking (text values up to 1024 chars, including dest and "
            "draft body), redacted safe observation fields, allowed operation/skill ids and recent "
            "receipt/verdict/focus/provenance metadata to the named Anthropic Claude Haiku 5.5 "
            "planner (claude-haiku-5-5) only; no raw DOM, hidden or sensitive controls, raw "
            "images, files or secrets leave the device."
        ),
        slots=(
            SlotPrompt(
                name="dest",
                label="Draft relative path",
                prompt="Enter draft path below drafts/ (input hidden): ",
                hidden=True,
            ),
            SlotPrompt(
                name="body",
                label="Draft body",
                prompt="Enter draft body text (input hidden): ",
                hidden=True,
            ),
        ),
        allowed_checks=("workspace_reader:exists", "workspace_reader:content"),
        requires_workspace=True,
    ),
}

PROFILE_NAMES = tuple(sorted(OPERATOR_PROFILES))
SKILL_NAMES = tuple(sorted({spec.skill_name for spec in OPERATOR_PROFILES.values()}))
PROFILE_BY_SKILL = {spec.skill_name: spec for spec in OPERATOR_PROFILES.values()}


def resolve_profile(name: str) -> OperatorProfile:
    """Resolve an allowlisted named profile; paths/files are never accepted."""
    if not isinstance(name, str) or name not in OPERATOR_PROFILES:
        raise OperatorUsageError(
            "unknown or disallowed operator profile",
            remediation=f"use one of: {', '.join(PROFILE_NAMES)}",
        )
    return OPERATOR_PROFILES[name]


def resolve_skill(name: str) -> tuple[OperatorProfile, str]:
    if not isinstance(name, str) or name not in PROFILE_BY_SKILL:
        raise OperatorUsageError(
            "unknown or disallowed reviewed skill",
            remediation=f"use one of: {', '.join(SKILL_NAMES)}",
        )
    return PROFILE_BY_SKILL[name], name


def resolve_skill_or_learned(name: str) -> tuple[OperatorProfile, str, bool]:
    """Resolve a reviewed builtin or an app-qualified learned procedure name.

    Learned names are validated for identifier shape and app prefix only here;
    existence, active status and scope binding are enforced against the private
    knowledge registry inside the operator session (fail closed when absent or
    disabled). Paths, files and arbitrary names are never accepted.
    """
    if isinstance(name, str) and name in PROFILE_BY_SKILL:
        return PROFILE_BY_SKILL[name], name, False
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 128
        or ".." in name
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or _SAFE_IDENT_RE.fullmatch(name) is None
    ):
        raise OperatorUsageError(
            "unknown or disallowed reviewed skill",
            remediation=f"use one of: {', '.join(SKILL_NAMES)} or an active learned skill name",
        )
    app, dot, rest = name.partition(".")
    if not dot or app not in OPERATOR_PROFILES or not rest:
        raise OperatorUsageError(
            "unknown or disallowed reviewed skill",
            remediation=f"use one of: {', '.join(SKILL_NAMES)} or an active learned skill name",
        )
    if any(ch.isspace() or ord(ch) < 32 for ch in name):
        raise OperatorUsageError("unknown or disallowed reviewed skill")
    return OPERATOR_PROFILES[app], name, True


def _validate_slot_value(name: str, value: str, *, spec: SlotPrompt) -> str:
    if not isinstance(value, str):
        raise OperatorUsageError(f"slot {name} must be text")
    if not value or not value.strip():
        raise OperatorUsageError(f"slot {name} must not be empty")
    encoded = value.encode("utf-8")
    if len(encoded) > spec.max_bytes:
        raise OperatorUsageError(f"slot {name} exceeds {spec.max_bytes} bytes")
    if "\x00" in value:
        raise OperatorUsageError(f"slot {name} must not contain NUL")
    return value


def build_task(
    profile: OperatorProfile,
    scope: Scope,
    *,
    goal: str,
    slots: Mapping[str, str],
    deadline_ms: int = 60_000,
) -> Task:
    """Build the trusted Task from an allowlisted profile and trusted local input."""
    if not isinstance(goal, str) or not goal.strip():
        raise OperatorUsageError("goal must be non-empty trusted local input")
    if len(goal.encode("utf-8")) > MAX_SENSITIVE_INPUT_BYTES or "\x00" in goal:
        raise OperatorUsageError("goal is too large or contains NUL")
    validated: dict[str, str] = {}
    specs = {item.name: item for item in profile.slots}
    if set(slots) != set(specs):
        raise OperatorUsageError(
            "trusted slots do not match the selected profile",
            remediation=f"provide exactly: {', '.join(sorted(specs))}",
        )
    for name, spec in specs.items():
        validated[name] = _validate_slot_value(name, slots[name], spec=spec)
    if profile.id == "orders":
        query_slot = Slot(kind=SlotKind.TEXT, value=validated["query"], origin=SlotOrigin.USER)
        return Task(
            v=1,
            id=new_uuid4(),
            profile=profile.task_profile,
            goal=goal,
            scope_id=scope.id,
            slots={"query": query_slot},
            checks=[
                Check(
                    reader="orders_search_reader",
                    subject="orders:search",
                    field="query",
                    op=CheckOp.EQ,
                    expected_slot="query",
                )
            ],
            allow=list(profile.operations),
            deadline_ms=deadline_ms,
        )
    if profile.id == "workspace":
        dest = validated["dest"]
        if (
            dest.startswith(("/", "\\", "~"))
            or ".." in Path(dest).parts
            or "\\" in dest
            or "://" in dest
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in dest)
        ):
            raise OperatorUsageError(
                "draft path must be a relative path below drafts/",
                remediation="use a relative path such as drafts/note.txt",
            )
        parts = dest.split("/")
        if len(parts) < 2 or parts[0] != "drafts" or any(part in ("", ".", "..") for part in parts):
            raise OperatorUsageError(
                "draft path must be inside the operator-designated drafts directory",
                remediation="use drafts/<name>.txt",
            )
        body = validated["body"]
        if len(body.encode("utf-8")) > 4096:
            raise OperatorUsageError("draft body exceeds the 4096-byte limit")
        return Task(
            v=1,
            id=new_uuid4(),
            profile=profile.task_profile,
            goal=goal,
            scope_id=scope.id,
            slots={
                "dest": Slot(kind=SlotKind.TEXT, value=dest, origin=SlotOrigin.USER),
                "body": Slot(kind=SlotKind.TEXT, value=body, origin=SlotOrigin.TRUSTED_READ),
            },
            checks=[
                Check(
                    reader="workspace_reader",
                    subject="workspace:draft",
                    field="content",
                    op=CheckOp.EQ,
                    expected_slot="body",
                ),
                Check(
                    reader="workspace_reader",
                    subject="workspace:draft",
                    field="exists",
                    op=CheckOp.EXISTS,
                    expected_slot=None,
                ),
            ],
            allow=list(profile.operations),
            deadline_ms=deadline_ms,
        )
    raise OperatorUsageError("profile has no reviewed task builder")


# ---------------------------------------------------------------------------
# Worker bootstrap intent (trusted private macOS control pipe)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkerIntent:
    profile: str
    goal: str
    slots: dict[str, str]
    account: str = DEFAULT_ACCOUNT
    workspace: str | None = None
    origin: str | None = None
    headless: bool = False
    explicit_skill: str | None = None


def parse_worker_intent(
    payload: bytes | str | Mapping[str, Any],
    *,
    default_workspace: Path | None = None,
) -> WorkerIntent:
    """Validate trusted intent supplied by the signed host bootstrap channel."""
    try:
        if isinstance(payload, (bytes, bytearray)):
            if len(payload) > 8192:
                raise ValueError("intent too large")
            raw = strict_json_loads(bytes(payload))
        elif isinstance(payload, str):
            encoded = payload.encode("utf-8")
            if len(encoded) > 8192:
                raise ValueError("intent too large")
            raw = strict_json_loads(encoded)
        else:
            raw = dict(payload)
    except Exception as exc:
        raise OperatorUsageError("trusted worker intent is malformed") from exc
    if not isinstance(raw, Mapping):
        raise OperatorUsageError("trusted worker intent must be an object")
    allowed = {
        "v",
        "profile",
        "goal",
        "slots",
        "account",
        "workspace",
        "origin",
        "headless",
        "skill",
    }
    if set(raw) - allowed:
        raise OperatorUsageError("trusted worker intent contains unsupported fields")
    if raw.get("v") != 1 or type(raw.get("v")) is not int:
        raise OperatorUsageError("trusted worker intent version must be 1")
    profile_name = raw.get("profile")
    profile = resolve_profile(profile_name if isinstance(profile_name, str) else "")
    goal = raw.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise OperatorUsageError("trusted worker intent goal is missing")
    raw_slots = raw.get("slots")
    if not isinstance(raw_slots, Mapping):
        raise OperatorUsageError("trusted worker intent slots are missing")
    slots: dict[str, str] = {}
    for key, value in raw_slots.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise OperatorUsageError("trusted worker intent slots must be text")
        slots[key] = value
    if set(slots) != {item.name for item in profile.slots}:
        raise OperatorUsageError("trusted worker intent slots do not match the profile")
    account = raw.get("account", DEFAULT_ACCOUNT)
    if not isinstance(account, str):
        raise OperatorUsageError("trusted worker intent account must be text")
    workspace_raw = raw.get("workspace")
    origin_raw = raw.get("origin")
    headless_raw = raw.get("headless", False)
    if type(headless_raw) is not bool:
        raise OperatorUsageError("trusted worker intent headless must be boolean")
    skill_raw = raw.get("skill")
    explicit_skill: str | None = None
    if skill_raw is not None:
        if not isinstance(skill_raw, str) or not skill_raw:
            raise OperatorUsageError("trusted worker intent skill must be a reviewed skill name")
        skill_profile, resolved_skill, _learned = resolve_skill_or_learned(skill_raw)
        if skill_profile.id != profile.id:
            raise OperatorUsageError("trusted worker intent skill does not match the profile")
        explicit_skill = resolved_skill
    workspace: str | None = None
    origin: str | None = None
    if profile.requires_workspace:
        candidate = workspace_raw if isinstance(workspace_raw, str) and workspace_raw else None
        if candidate is None:
            if default_workspace is None:
                raise OperatorUsageError("trusted worker intent requires a workspace path")
            candidate = str(default_workspace)
        path = Path(candidate)
        _reject_unsafe_path(path, label="workspace")
        workspace = str(path)
    elif workspace_raw is not None:
        raise OperatorUsageError("workspace option is not valid for this profile")
    if profile.requires_origin:
        if not isinstance(origin_raw, str) or not origin_raw.strip():
            raise OperatorUsageError("trusted worker intent requires an explicit origin")
        origin = origin_raw
    elif origin_raw is not None:
        raise OperatorUsageError("origin option is not valid for this profile")
    # Validate slot values now without doing side effects.
    for spec in profile.slots:
        _validate_slot_value(spec.name, slots[spec.name], spec=spec)
    # Validate task building against a placeholder scope.
    placeholder_scope = Scope(
        v=1,
        id="00000000-0000-4000-8000-000000000000",
        account=account,
        roots=[workspace] if workspace else [],
        origins=[origin] if origin else [],
        windows=[],
        policy_rev=1,
    )
    build_task(profile, placeholder_scope, goal=goal, slots=slots)
    return WorkerIntent(
        profile=profile.id,
        goal=goal,
        slots=slots,
        account=account,
        workspace=workspace,
        origin=origin,
        headless=headless_raw,
        explicit_skill=explicit_skill,
    )


def validate_run_id(value: str) -> str:
    if not isinstance(value, str) or _RUN_ID_RE.fullmatch(value) is None or ".." in value:
        raise OperatorUsageError(
            "run identifier is invalid",
            remediation="pass the opaque RUN_ID shown by the terminal report",
        )
    return value


def validate_scope_id(value: str) -> str:
    if not isinstance(value, str) or _SCOPE_ID_RE.fullmatch(value) is None or ".." in value:
        raise OperatorUsageError(
            "scope identifier is invalid",
            remediation="pass the opaque scope id shown by status/review",
        )
    return value


def validate_uuid4(value: str, *, label: str) -> str:
    if not isinstance(value, str) or _UUID4_RE.fullmatch(value) is None:
        raise OperatorStorageError(f"{label} is not a valid UUIDv4")
    return value


def new_scope_id() -> str:
    return str(uuid.uuid4())


@dataclass(frozen=True)
class OperatorLaunch:
    profile: OperatorProfile
    explicit_skill: str | None
    account: str
    workspace: str | None
    origin: str | None
    headless: bool
    extra: Mapping[str, Any] = field(default_factory=dict)
