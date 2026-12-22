"""Non-blocking per-user session lease shared by every writer lane.

The lease is an OS advisory exclusive lock (``flock`` on POSIX) held on an
owner-only lock file.  It is process-scoped and automatically released by the
kernel if a holder crashes, so a leftover lock file never becomes a stale
lock.  Acquisition is always non-blocking; a second worker process fails
closed with :class:`SessionLockedError` instead of waiting or mutating.

A supplied lease must also be live and exclusively claimed by at most one run
at a time; the run releases only its claim in ``finally`` and never releases a
caller-owned OS lease.  The default path resolves the account home through the
password database instead of relying on ambient ``HOME`` so it stays stable
when a macOS host launches workers with different per-worker ``HOME`` values.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import pwd
import stat
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..contracts.errors import DeskAgentError, ErrorCode

__all__ = [
    "SessionLease",
    "SessionLeaseError",
    "SessionLockError",
    "SessionLockedError",
    "acquire_session_lock",
    "default_lock_path",
]


class SessionLeaseError(DeskAgentError):
    """Base error for session lease acquisition or validation."""

    code = ErrorCode.BLOCKED


class SessionLockError(SessionLeaseError):
    """The lock file or its directory could not be used safely."""


class SessionLockedError(SessionLeaseError):
    """Another live process or active run owns the user-session writer lease."""

    def __init__(self, message: str = "another worker owns the user-session lock") -> None:
        super().__init__(message)


def _stable_account_home() -> Path:
    """Return the account home from the password database, independent of HOME."""
    try:
        entry = pwd.getpwuid(os.geteuid())
        home = entry.pw_dir
        if isinstance(home, str) and home and Path(home).is_absolute():
            return Path(home)
    except (KeyError, OSError, AttributeError):
        pass
    return Path.home()


def _validate_directory(path: Path, *, create: bool) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if not create:
            raise SessionLockError("session lock directory does not exist") from None
        try:
            path.mkdir(mode=0o700, parents=True, exist_ok=False)
        except FileExistsError:
            # A concurrent creation or symlink raced us; re-lstat and validate.
            pass
        except OSError as exc:
            raise SessionLockError("session lock directory could not be created") from exc
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise SessionLockError("session lock directory could not be inspected") from exc
    except OSError as exc:
        raise SessionLockError("session lock directory could not be inspected") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise SessionLockError("session lock directory must be a real directory")
    if info.st_uid != os.geteuid():
        raise SessionLockError("session lock directory is not owned by the current user")
    if info.st_mode & 0o022:
        raise SessionLockError("session lock directory must not be group/world writable")


def default_lock_path() -> Path:
    """Return the stable owner-only per-user session lock path.

    The root is validated with lstat and only created fresh with mode 0700;
    an existing path is never chmodded (so a symlink target is never touched).
    """
    home = _stable_account_home()
    if sys.platform == "darwin":
        root = home / "Library" / "Application Support" / "DeskAgent"
    else:
        root = home / ".local" / "state" / "deskagent"
    _validate_directory(root, create=True)
    return root / "session.lock"


def _validate_parent(parent: Path) -> None:
    _validate_directory(parent, create=True)


@dataclass
class SessionLease:
    """An acquired exclusive per-user session writer lease."""

    path: Path
    owner: str
    fd: int
    acquired_ns: int
    token: str = field(default_factory=lambda: str(uuid.uuid4()))
    _released: bool = field(default=False, repr=False, compare=False)
    _claim_owner: str | None = field(default=None, repr=False, compare=False)
    _claim_lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    @property
    def held(self) -> bool:
        with self._claim_lock:
            if self._released:
                return False
            try:
                info = os.fstat(self.fd)
            except OSError:
                return False
            return stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()

    @property
    def claimed(self) -> bool:
        with self._claim_lock:
            return self._claim_owner is not None

    @property
    def claim_owner(self) -> str | None:
        with self._claim_lock:
            return self._claim_owner

    def claim(self, owner: str) -> None:
        """Exclusively claim a live lease for one active run."""
        if not isinstance(owner, str) or not owner:
            raise SessionLockError("lease claim requires an opaque owner token")
        with self._claim_lock:
            if not self.held:
                raise SessionLockedError("session lease is not held")
            if self._claim_owner is not None:
                raise SessionLockedError("session lease is already in use by another run")
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN):
                    raise SessionLockedError("session lease lock is no longer held") from exc
                raise SessionLockError("session lease could not be validated") from exc
            self._claim_owner = owner

    def release_claim(self, owner: str) -> bool:
        """Release only this run's claim without releasing the caller's lease."""
        with self._claim_lock:
            if self._claim_owner is None or self._claim_owner != owner:
                return False
            self._claim_owner = None
            return True

    def metadata(self) -> dict[str, Any]:
        return {
            "v": 1,
            "pid": os.getpid(),
            "owner": self.owner,
            "token": self.token,
            "acquired_ns": self.acquired_ns,
        }

    def release(self) -> None:
        with self._claim_lock:
            if self._released:
                return
            if self._claim_owner is not None:
                raise SessionLockError("session lease is claimed by an active run")
            self._released = True
            fd = self.fd
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)

    def __enter__(self) -> SessionLease:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()

    def __del__(self) -> None:  # pragma: no cover - defensive cleanup
        with contextlib.suppress(Exception):
            self.release()


def acquire_session_lock(
    path: str | Path | None = None,
    *,
    owner: str = "deskagent",
    lock_path: str | Path | None = None,
) -> SessionLease:
    """Acquire the non-blocking exclusive session lock or fail closed."""
    raw = path if path is not None else lock_path
    target = Path(raw).expanduser() if raw is not None else default_lock_path()
    if ".." in target.parts:
        raise SessionLockError("session lock path must not contain parent traversal")
    _validate_parent(target.parent)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags, 0o600)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SessionLockError("session lock file must not be a symlink") from exc
        raise SessionLockError("session lock file could not be opened safely") from exc
    fd_owned = True
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise SessionLockError("session lock target is not a regular file")
        if info.st_uid != os.geteuid():
            raise SessionLockError("session lock file is not owned by the current user")
        if info.st_nlink != 1:
            raise SessionLockError("session lock file must not be hard linked")
        if info.st_mode & 0o077:
            os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SessionLockedError() from exc
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise SessionLockedError() from exc
            raise SessionLockError("session lock could not be acquired") from exc
        lease = SessionLease(
            path=target,
            owner=owner,
            fd=fd,
            acquired_ns=time.monotonic_ns(),
        )
        payload = json.dumps(lease.metadata(), sort_keys=True, separators=(",", ":")).encode()
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload + b"\n")
            os.fsync(fd)
        except OSError:
            lease._released = True
            fd_owned = False
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)
            raise SessionLockError("session lock metadata could not be written") from None
        fd_owned = False
        return lease
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        raise
