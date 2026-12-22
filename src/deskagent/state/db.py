"""Owner-only SQLite storage and database configuration for ticket 04.

The journal lives in an application-data directory chosen with
``platformdirs``. On POSIX the directory must be mode 0700 and every database
file (``db``, ``-wal``, ``-shm``, ``-journal``) mode 0600, owned by the current
user and not a symlink. On Windows an owner-only ACL is applied with
``icacls``. Unsafe paths or permissions are refused rather than repaired.

SQLite is opened in WAL mode with ``synchronous=FULL``, ``foreign_keys=ON``,
``busy_timeout=1000`` ms, in-memory temporary storage and ``secure_delete=ON``.
Writes use ``BEGIN IMMEDIATE`` transactions: one writer commits at a time and
a busy or disk-full failure is surfaced as a typed error instead of silently
proceeding. Schema migrations run inside a transaction through
:mod:`deskagent.state.migrations`.
"""

from __future__ import annotations

import contextlib
import getpass
import os
import sqlite3
import stat
import subprocess
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..contracts.errors import DeskAgentError, ErrorCode
from .migrations import apply_migrations

__all__ = [
    "DEFAULT_DB_FILENAME",
    "DIR_MODE",
    "FILE_MODE",
    "Database",
    "DiskFullError",
    "JournalBusyError",
    "JournalError",
    "JournalSchemaError",
    "ReceiptNotFoundError",
    "ReceiptStateError",
    "StateConflictError",
    "StateDirectory",
    "StateError",
    "StorageError",
    "UnresolvedReviewRequired",
    "UnsafePathError",
    "UnsafePermissionsError",
    "default_data_dir",
    "prepare_state_directory",
    "secure_file_check",
]

DEFAULT_APP_NAME = "deskagent"
DEFAULT_DB_FILENAME = "journal.sqlite3"
DIR_MODE = 0o700
FILE_MODE = 0o600
BUSY_TIMEOUT_MS = 1000
WAL_SUFFIXES = ("", "-wal", "-shm", "-journal")


class StateError(DeskAgentError):
    """Base error for ticket-04 journal, budget and state failures."""

    code = ErrorCode.INVALID


class JournalError(StateError):
    """A journal operation was rejected or could not be completed."""


class StorageError(JournalError):
    """SQLite could not read or write the journal."""

    code = ErrorCode.UNAVAILABLE


class DiskFullError(StorageError):
    """The database or its temporary state could not be persisted (disk full)."""

    code = ErrorCode.UNAVAILABLE


class JournalBusyError(StorageError):
    """Another writer held the single-writer lock past busy_timeout."""

    code = ErrorCode.BLOCKED


class UnsafePathError(JournalError):
    """A state path was a symlink, wrong file type or inside a workspace root."""

    code = ErrorCode.REFUSAL


class UnsafePermissionsError(UnsafePathError):
    """A directory or database file had unsafe ownership or permissions."""


class StateConflictError(JournalError):
    """Compare-and-swap failed because the receipt or row changed concurrently."""

    code = ErrorCode.STALE


class ReceiptNotFoundError(JournalError):
    """No receipt exists with the requested identifier."""

    code = ErrorCode.STALE


class ReceiptStateError(JournalError):
    """A requested receipt transition is not valid."""


class UnresolvedReviewRequired(JournalError):
    """Purge requires explicit operator review of unresolved writes first."""

    code = ErrorCode.REFUSAL
    receipt_ids: tuple[str, ...]

    def __init__(self, message: str, *, receipt_ids: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.receipt_ids = tuple(receipt_ids)


class JournalSchemaError(StorageError):
    """The stored schema could not be verified."""


@dataclass(frozen=True)
class StateDirectory:
    """Validated owner-only application state directory layout."""

    root: Path
    db_path: Path
    tmp_path: Path


def default_data_dir() -> Path:
    """Return the per-user application data directory using platformdirs."""
    from platformdirs import user_data_dir

    return Path(user_data_dir(DEFAULT_APP_NAME, appauthor=False, roaming=False))


def _is_windows() -> bool:
    return os.name == "nt"


def _windows_secure_acl(path: Path, *, directory: bool) -> None:
    """Apply owner-only ACL on Windows, failing closed if icacls fails."""
    if not _is_windows():  # pragma: no cover - platform guard
        return
    try:
        user = os.environ.get("USERNAME") or getpass.getuser()
    except Exception as exc:  # pragma: no cover - Windows fallback
        raise UnsafePermissionsError("unable to determine Windows user for ACL") from exc
    grant = f"{user}:(OI)(CI)F" if directory else f"{user}:F"
    try:
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", grant],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:  # pragma: no cover - Windows fallback
        raise UnsafePermissionsError("icacls is unavailable to enforce owner-only ACL") from exc
    if result.returncode != 0:  # pragma: no cover - Windows fallback
        raise UnsafePermissionsError("unable to apply owner-only ACL on " + path.name)


def _require_secure_stat(path: Path, *, directory: bool) -> os.stat_result:
    """Inspect path without following symlinks and enforce owner-only mode."""
    try:
        info = os.lstat(path)
    except FileNotFoundError as exc:
        raise UnsafePathError(f"state path is missing: {path.name}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise UnsafePathError(f"symlink refused for state path: {path.name}")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise UnsafePathError(f"state directory path is not a directory: {path.name}")
    elif not stat.S_ISREG(info.st_mode):
        raise UnsafePathError(f"state file path is not a regular file: {path.name}")
    if not _is_windows():
        if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
            raise UnsafePermissionsError(
                f"state path is not owned by the current user: {path.name}"
            )
        expected = DIR_MODE if directory else FILE_MODE
        if stat.S_IMODE(info.st_mode) != expected:
            raise UnsafePermissionsError(
                f"unsafe permissions on state path {path.name}: "
                f"{oct(stat.S_IMODE(info.st_mode))} (expected {oct(expected)})"
            )
    return info


def secure_file_check(path: Path, *, directory: bool) -> None:
    """Public permission/symlink check used by tests and recovery helpers."""
    _require_secure_stat(path, directory=directory)


def _make_secure_directory(path: Path, *, allowed_roots: Sequence[Path] = ()) -> None:
    path = Path(path)
    if path.is_symlink():
        raise UnsafePathError(f"symlink refused for state directory: {path.name}")
    if allowed_roots:
        resolved = path.resolve(strict=False)
        for root in allowed_roots:
            allowed = Path(root).resolve(strict=False)
            if resolved == allowed or allowed in resolved.parents:
                raise UnsafePathError("state directory must be outside allowed workspace roots")
    existed = path.exists() or os.path.lexists(path)
    if existed:
        _require_secure_stat(path, directory=True)
        if _is_windows():  # pragma: no cover - platform guard
            _windows_secure_acl(path, directory=True)
        return
    try:
        path.mkdir(parents=True, mode=DIR_MODE, exist_ok=True)
        os.chmod(path, DIR_MODE)
    except OSError as exc:
        raise StorageError("unable to create private state directory") from exc
    _require_secure_stat(path, directory=True)
    if _is_windows():  # pragma: no cover - platform guard
        _windows_secure_acl(path, directory=True)


def _ensure_secure_file(path: Path) -> bool:
    """Ensure file exists owner-only; return True if it already existed."""
    if os.path.lexists(path):
        _require_secure_stat(path, directory=False)
        if _is_windows():  # pragma: no cover - platform guard
            _windows_secure_acl(path, directory=False)
        return True
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(path, flags, FILE_MODE)
    except FileExistsError:
        _require_secure_stat(path, directory=False)
        return True
    except OSError as exc:
        raise StorageError(f"unable to create state file: {path.name}") from exc
    try:
        os.fchmod(fd, FILE_MODE)
    finally:
        os.close(fd)
    _require_secure_stat(path, directory=False)
    if _is_windows():  # pragma: no cover - platform guard
        _windows_secure_acl(path, directory=False)
    return False


def _validate_db_filename(filename: str) -> str:
    if (
        not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or filename.startswith(".")
    ):
        raise UnsafePathError("database filename must be a simple hidden-free name")
    return filename


def _sidecar_paths(db_path: Path) -> tuple[Path, ...]:
    base = db_path.name
    return tuple(db_path.parent / f"{base}{suffix}" for suffix in WAL_SUFFIXES if suffix)


def prepare_state_directory(
    data_dir: str | Path | None = None,
    *,
    allowed_roots: Sequence[str | Path] = (),
    db_filename: str = DEFAULT_DB_FILENAME,
) -> StateDirectory:
    """Create/verify the owner-only state directory and database file."""
    filename = _validate_db_filename(db_filename)
    root = Path(data_dir) if data_dir is not None else default_data_dir()
    root = root.expanduser()
    if not root.is_absolute():
        root = root.absolute()
    roots = tuple(Path(item).expanduser() for item in allowed_roots)
    _make_secure_directory(root, allowed_roots=roots)
    tmp_path = root / "tmp"
    _make_secure_directory(tmp_path, allowed_roots=roots)
    db_path = root / filename
    if db_path.is_symlink():
        raise UnsafePathError("symlink refused for database file")
    _ensure_secure_file(db_path)
    for sidecar in _sidecar_paths(db_path):
        if os.path.lexists(sidecar):
            if sidecar.is_symlink():
                raise UnsafePathError("symlink refused for database sidecar")
            _require_secure_stat(sidecar, directory=False)
    return StateDirectory(root=root, db_path=db_path, tmp_path=tmp_path)


def classify_sqlite_error(exc: sqlite3.Error) -> JournalError:
    """Map sqlite errors to typed fail-closed journal errors."""
    code = getattr(exc, "sqlite_errorcode", None)
    message = str(exc).lower()
    if code in (5, 6) or "locked" in message or "busy" in message:
        return JournalBusyError("journal is busy with another writer")
    if code == 13 or "database or disk is full" in message or "disk full" in message:
        return DiskFullError("journal could not persist data: disk full")
    if code in (10, 14) or "disk i/o error" in message or "i/o error" in message:
        return StorageError("journal storage I/O error")
    if code == 8 or "readonly" in message or "read-only" in message:
        return StorageError("journal storage is read-only")
    if code == 11 or "malformed" in message or "corrupt" in message:
        return StorageError("journal database is corrupt")
    if isinstance(exc, sqlite3.IntegrityError):
        return JournalError("journal constraint rejected the operation")
    return StorageError("journal storage operation failed")


class Database:
    """Single-writer SQLite connection with WAL/FULL and permission checks."""

    def __init__(
        self,
        path: str | Path,
        *,
        lock: threading.RLock | None = None,
        verify_on_write: bool = True,
    ) -> None:
        self.path = Path(path)
        self._lock = lock if lock is not None else threading.RLock()
        self._verify_on_write = verify_on_write
        self._closed = False
        existed_before: set[Path] = set()
        _require_secure_stat(self.path.parent, directory=True)
        _ensure_secure_file(self.path)
        for sidecar in _sidecar_paths(self.path):
            if os.path.lexists(sidecar):
                if sidecar.is_symlink():
                    raise UnsafePathError("symlink refused for database sidecar")
                _require_secure_stat(sidecar, directory=False)
                existed_before.add(sidecar)
        try:
            self.connection = sqlite3.connect(
                str(self.path),
                timeout=BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
                check_same_thread=False,
            )
        except sqlite3.Error as exc:
            raise classify_sqlite_error(exc) from exc
        self.connection.row_factory = sqlite3.Row
        try:
            self._configure()
            apply_migrations(self.connection)
            self._secure_sidecars(existed_before)
            self._verify_pragmas()
        except BaseException:
            self.connection.close()
            self._closed = True
            raise

    def _configure(self) -> None:
        try:
            self.connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            self.connection.execute("PRAGMA foreign_keys = ON")
            row = self.connection.execute("PRAGMA journal_mode = WAL").fetchone()
            if row is None or str(row[0]).lower() != "wal":
                raise JournalSchemaError("unable to enable SQLite WAL mode")
            self.connection.execute("PRAGMA synchronous = FULL")
            self.connection.execute("PRAGMA temp_store = MEMORY")
            self.connection.execute("PRAGMA secure_delete = ON")
        except sqlite3.Error as exc:
            raise classify_sqlite_error(exc) from exc

    def _verify_pragmas(self) -> None:
        try:
            checks = {
                "busy_timeout": (self.connection.execute("PRAGMA busy_timeout").fetchone(), 1000),
                "foreign_keys": (self.connection.execute("PRAGMA foreign_keys").fetchone(), 1),
                "journal_mode": (
                    self.connection.execute("PRAGMA journal_mode").fetchone(),
                    "wal",
                ),
                "synchronous": (self.connection.execute("PRAGMA synchronous").fetchone(), 2),
            }
        except sqlite3.Error as exc:
            raise classify_sqlite_error(exc) from exc
        for name, (row, expected) in checks.items():
            if row is None:
                raise JournalSchemaError(f"unable to verify SQLite pragma {name}")
            value = row[0]
            if name == "journal_mode":
                value = str(value).lower()
            if value != expected:
                raise JournalSchemaError(f"unexpected SQLite pragma {name}: {value!r}")

    def _secure_sidecars(self, existed_before: set[Path]) -> None:
        for sidecar in _sidecar_paths(self.path):
            if not os.path.lexists(sidecar):
                continue
            if sidecar.is_symlink():
                raise UnsafePathError("symlink refused for database sidecar")
            if sidecar not in existed_before:
                try:
                    if not _is_windows():
                        os.chmod(sidecar, FILE_MODE)
                    else:  # pragma: no cover - platform guard
                        _windows_secure_acl(sidecar, directory=False)
                except OSError as exc:
                    raise UnsafePermissionsError("unable to secure database sidecar") from exc
            _require_secure_stat(sidecar, directory=False)

    def verify_storage_safe(self) -> None:
        """Recheck directory, database and sidecars before each write."""
        _require_secure_stat(self.path.parent, directory=True)
        _require_secure_stat(self.path, directory=False)
        for sidecar in _sidecar_paths(self.path):
            if os.path.lexists(sidecar):
                if sidecar.is_symlink():
                    raise UnsafePathError("symlink refused for database sidecar")
                _require_secure_stat(sidecar, directory=False)

    @property
    def closed(self) -> bool:
        return self._closed

    def _require_open(self) -> None:
        if self._closed:
            raise StorageError("journal is closed")

    @contextlib.contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Run one single-writer ``BEGIN IMMEDIATE`` transaction.

        Any failure (including commit failure such as disk full) rolls the
        transaction back and raises a typed error, so callers never observe a
        partially persisted transition.
        """
        self._require_open()
        with self._lock:
            if self._verify_on_write:
                self.verify_storage_safe()
            try:
                self.connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise classify_sqlite_error(exc) from exc
            try:
                yield self.connection
            except BaseException as exc:
                self._rollback_quietly()
                if isinstance(exc, sqlite3.Error):
                    raise classify_sqlite_error(exc) from exc
                raise
            try:
                self.connection.execute("COMMIT")
            except BaseException as exc:
                self._rollback_quietly()
                if isinstance(exc, sqlite3.Error):
                    raise classify_sqlite_error(exc) from exc
                raise

    @contextlib.contextmanager
    def read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """Serialize local reads under the connection lock."""
        self._require_open()
        with self._lock:
            yield self.connection

    def _rollback_quietly(self) -> None:
        try:
            if self.connection.in_transaction:
                self.connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    def checkpoint(self) -> None:
        """Best-effort WAL checkpoint after privacy purges."""
        self._require_open()
        # A concurrent reader may block truncation; purge already committed.
        with self._lock, contextlib.suppress(sqlite3.Error):
            self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self.connection.close()
            except sqlite3.Error as exc:
                raise classify_sqlite_error(exc) from exc
            finally:
                self._closed = True


# Temporary SQLite state is configured as MEMORY. The helper below exists so
# operator tooling can assert a private temp directory lives outside workspace
# roots when a caller needs an on-disk temporary file.
def private_temp_dir(
    state_directory: StateDirectory,
    *,
    allowed_roots: Sequence[str | Path] = (),
) -> Path:
    """Return the owner-only temp directory under the application data dir."""
    tmp_path = state_directory.tmp_path
    resolved = tmp_path.resolve(strict=False)
    for root in allowed_roots:
        allowed = Path(root).resolve(strict=False)
        if resolved == allowed or allowed in resolved.parents:
            raise UnsafePathError("temporary state must be outside allowed workspace roots")
    _require_secure_stat(tmp_path, directory=True)
    return tmp_path
