"""Scoped, descriptor-pinned workspace file operations for ticket 07.

All operations traverse from a pinned root directory file descriptor using
component-wise ``openat`` (``dir_fd``) calls with ``O_NOFOLLOW``,
``O_DIRECTORY`` on parents and strict owner/permission/link checks.  Paths are
relative resource names resolved beneath the descriptor's root; absolute
paths, parent traversal, control characters, symlinks, hard links, special
files and root-path inode swaps are refused.  Draft creation writes an
exclusive 0600 temporary file in the destination directory, fsyncs it, links
it into place without replacement, unlinks the temporary name, fsyncs the
directory, and independently re-opens and compares exact bytes by digest.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import secrets
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from ...contracts.errors import ContractError, ErrorCode

__all__ = [
    "MAX_DRAFT_BYTES",
    "MAX_FIND_RESULTS",
    "MAX_READ_BYTES",
    "DraftExistsError",
    "Workspace",
    "WorkspaceCreateResult",
    "WorkspaceDescriptor",
    "WorkspaceEncodingError",
    "WorkspaceError",
    "WorkspaceFindMatch",
    "WorkspaceFindResult",
    "WorkspacePartialSideEffectError",
    "WorkspacePathError",
    "WorkspacePublishedError",
    "WorkspaceReadResult",
    "WorkspaceStaleError",
    "WorkspaceTimeoutError",
    "WorkspaceTooLargeError",
    "WorkspaceUncertainError",
    "WorkspaceUnsafeFileError",
    "open_workspace",
    "validate_relative_path",
]

MAX_READ_BYTES = 32 * 1024
MAX_DRAFT_BYTES = 4 * 1024
MAX_FIND_RESULTS = 20
MAX_PATH_BYTES = 1024
MAX_FIND_DEPTH = 32
_TEMP_PREFIX = ".deskagent-draft-"
_TEMP_SUFFIX = ".tmp"


class WorkspaceError(ContractError):
    """Base refusal for scoped workspace operations."""

    code = ErrorCode.REFUSAL


class WorkspacePathError(WorkspaceError):
    """A resource path was absolute, traversing, or otherwise unsafe."""

    code = ErrorCode.REFUSAL


class WorkspaceUnsafeFileError(WorkspaceError):
    """A file was a symlink, hard link, special file or unsafe permission."""

    code = ErrorCode.REFUSAL


class WorkspaceStaleError(WorkspaceError):
    """A pinned root, parent directory or file identity changed during access."""

    code = ErrorCode.STALE


class WorkspaceEncodingError(WorkspaceError):
    """A resource was binary or not valid UTF-8 text."""

    code = ErrorCode.INVALID


class WorkspaceTooLargeError(WorkspaceError):
    """A resource or draft exceeded its declared byte limit."""

    code = ErrorCode.BUDGET


class WorkspaceTimeoutError(WorkspaceError):
    """The operation's caller supplied deadline elapsed."""

    code = ErrorCode.TIMEOUT


class WorkspaceUncertainError(WorkspaceError):
    """A filesystem state cannot be attributed safely."""

    code = ErrorCode.UNCERTAIN


class DraftExistsError(WorkspaceError):
    """Create-only destination already exists; it is never replaced."""

    code = ErrorCode.REFUSAL


def _euid() -> int:
    if not hasattr(os, "geteuid"):  # pragma: no cover - non-POSIX guard
        raise WorkspaceError("workspace operations require POSIX ownership checks")
    return os.geteuid()


def _has_nul_or_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _check_dir_stat(info: os.stat_result, *, label: str) -> None:
    if not stat.S_ISDIR(info.st_mode):
        raise WorkspaceUnsafeFileError(f"{label} is not a directory")
    if info.st_uid != _euid():
        raise WorkspaceUnsafeFileError(f"{label} is not owned by the current user")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise WorkspaceUnsafeFileError(f"{label} is group or world writable")


def _check_file_stat(info: os.stat_result, *, label: str) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise WorkspaceUnsafeFileError(f"{label} is not a regular file")
    if info.st_uid != _euid():
        raise WorkspaceUnsafeFileError(f"{label} is not owned by the current user")
    if info.st_nlink != 1:
        raise WorkspaceUnsafeFileError(f"{label} must have exactly one hard link")
    if stat.S_IMODE(info.st_mode) & 0o022:
        raise WorkspaceUnsafeFileError(f"{label} is group or world writable")


def _parse_relative_path(value: object, *, label: str, allow_root: bool = False) -> tuple[str, ...]:
    if not isinstance(value, str) or not value:
        raise WorkspacePathError(f"{label} must be a non-empty relative path")
    if "\x00" in value or _has_nul_or_control(value):
        raise WorkspacePathError(f"{label} must not contain control characters")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise WorkspacePathError(f"{label} must be valid UTF-8") from exc
    if len(encoded) > MAX_PATH_BYTES:
        raise WorkspacePathError(f"{label} exceeds {MAX_PATH_BYTES} UTF-8 bytes")
    if value.startswith("/") or value.startswith("\\") or value.startswith("~"):
        raise WorkspacePathError(f"{label} must be relative to the workspace root")
    if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
        raise WorkspacePathError(f"{label} must not contain a drive prefix")
    if allow_root and value == ".":
        return ()
    if value.endswith("/"):
        raise WorkspacePathError(f"{label} must not end with a separator")
    parts = value.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise WorkspacePathError(f"{label} must not contain empty, '.' or '..' components")
    return tuple(parts)


def open_workspace(descriptor: WorkspaceDescriptor) -> Workspace:
    """Open the platform-appropriate workspace; macOS always hardens via APFS."""
    workspace = Workspace(descriptor)
    if os.uname().sysname == "Darwin":
        from ..desktop.macos import open_hardened_workspace

        return cast(Workspace, open_hardened_workspace(workspace))
    return workspace


def validate_relative_path(
    value: object, *, label: str = "resource", allow_root: bool = False
) -> tuple[str, ...]:
    """Public lexical path validator shared with instruction 07 resolution."""
    return _parse_relative_path(value, label=label, allow_root=allow_root)


@dataclass(frozen=True)
class WorkspaceDescriptor:
    """Immutable operator-designated workspace root and draft directory."""

    id: str
    root: Path
    draft_dir: str = "drafts"
    scope: str = "workspace"
    max_read_bytes: int = MAX_READ_BYTES
    max_find_results: int = MAX_FIND_RESULTS
    max_draft_bytes: int = MAX_DRAFT_BYTES
    draft_parts: tuple[str, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id or len(self.id) > 64:
            raise WorkspaceError("workspace id must be a non-empty identifier")
        allowed_id = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-"
        if any(ch not in allowed_id for ch in self.id) or ".." in self.id:
            raise WorkspaceError("workspace id is not a safe opaque identifier")
        if not isinstance(self.root, Path):
            raise WorkspaceError("workspace root must be a pathlib.Path")
        root_text = str(self.root)
        if not self.root.is_absolute() or "\x00" in root_text or _has_nul_or_control(root_text):
            raise WorkspaceError("workspace root must be an absolute safe path")
        if not isinstance(self.scope, str) or not self.scope:
            raise WorkspaceError("workspace scope must be a non-empty identifier")
        draft_parts = _parse_relative_path(self.draft_dir, label="draft directory")
        if not draft_parts:
            raise WorkspaceError("draft directory must name a directory beneath the root")
        object.__setattr__(self, "draft_parts", draft_parts)
        for name, value, upper in (
            ("max_read_bytes", self.max_read_bytes, MAX_READ_BYTES),
            ("max_draft_bytes", self.max_draft_bytes, MAX_DRAFT_BYTES),
            ("max_find_results", self.max_find_results, MAX_FIND_RESULTS),
        ):
            if type(value) is not int or value <= 0 or value > upper:
                raise WorkspaceError(f"{name} must be a positive integer no greater than {upper}")


@dataclass(frozen=True)
class WorkspaceReadResult:
    """Verified UTF-8 read result plus digest and immutable target identity."""

    text: str
    bytes: int
    sha256: str
    ref: str
    identity: tuple[int, int]

    def as_dict(self) -> dict[str, Any]:
        return {"text": self.text, "bytes": self.bytes, "sha256": self.sha256, "ref": self.ref}


@dataclass(frozen=True)
class WorkspaceFindMatch:
    ref: str
    line: int

    def as_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "line": self.line}


@dataclass(frozen=True)
class WorkspaceFindResult:
    results: tuple[WorkspaceFindMatch, ...]
    truncated: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "results": [match.as_dict() for match in self.results],
            "count": len(self.results),
            "truncated": self.truncated,
        }


@dataclass(frozen=True)
class WorkspaceCreateResult:
    created: bool
    bytes: int
    receipt: str
    sha256: str
    identity: tuple[int, int]
    ref: str

    def as_dict(self) -> dict[str, Any]:
        return {"created": self.created, "bytes": self.bytes, "receipt": self.receipt}


class WorkspacePublishedError(WorkspaceUncertainError):
    """A draft was linked but post-publication cleanup/verification failed.

    ``published`` carries the immutable identity and digest of the original
    temporary inode that was intended to be published, so callers can record
    the ambiguous effect and reconcile independently without deleting or
    overwriting unknown files.
    """

    def __init__(self, message: str, *, published: WorkspaceCreateResult) -> None:
        super().__init__(message)
        self.published = published


class WorkspacePartialSideEffectError(WorkspaceUncertainError):
    """Directories were created before a draft operation was interrupted."""

    def __init__(self, message: str, *, created_directories: tuple[str, ...]) -> None:
        super().__init__(message)
        self.created_directories = created_directories


@dataclass(frozen=True)
class WorkspaceProbe:
    exists: bool
    regular: bool
    nlink: int
    dev: int | None
    ino: int | None
    size: int | None
    sha256: str | None


def _guard_or_raise(guard: Callable[[], None] | None) -> None:
    if guard is not None:
        guard()


class Workspace:
    """Pinned root-FD workspace facade implementing the ticket 07 file operations."""

    def __init__(self, descriptor: WorkspaceDescriptor) -> None:
        if not isinstance(descriptor, WorkspaceDescriptor):
            raise WorkspaceError("workspace requires a WorkspaceDescriptor")
        if os.name != "posix":  # pragma: no cover - target platforms only
            raise WorkspaceError("workspace operations require a POSIX filesystem")
        self.descriptor = descriptor
        self.root_path = descriptor.root
        root_text = str(self.root_path)
        try:
            info = os.lstat(root_text)
        except OSError as exc:
            raise WorkspaceError("workspace root is unavailable") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise WorkspaceUnsafeFileError("workspace root must be a real directory")
        _check_dir_stat(info, label="workspace root")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(root_text, flags)
        except OSError as exc:
            raise WorkspaceError("unable to open workspace root") from exc
        try:
            fst = os.fstat(fd)
            if (
                not stat.S_ISDIR(fst.st_mode)
                or fst.st_dev != info.st_dev
                or fst.st_ino != info.st_ino
            ):
                raise WorkspaceStaleError("workspace root identity changed while opening")
            _check_dir_stat(fst, label="workspace root")
        except BaseException:
            os.close(fd)
            raise
        self._root_fd = fd
        self._root_identity = (int(fst.st_dev), int(fst.st_ino))
        self._closed = False
        self._draft_parts = _parse_relative_path(descriptor.draft_dir, label="draft directory")

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            with contextlib.suppress(OSError):
                os.close(self._root_fd)

    def __enter__(self) -> Workspace:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        del exc_type, exc, tb
        self.close()

    def _require_open(self) -> None:
        if self._closed:
            raise WorkspaceError("workspace is closed")

    def _dup_root(self) -> int:
        self._require_open()
        fd = os.dup(self._root_fd)
        os.set_inheritable(fd, False)
        return fd

    def _root_identity_current(self) -> tuple[int, int]:
        try:
            info = os.lstat(str(self.root_path))
        except OSError as exc:
            raise WorkspaceStaleError("workspace root path is no longer available") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise WorkspaceStaleError("workspace root path is no longer a real directory")
        _check_dir_stat(info, label="workspace root")
        current = (int(info.st_dev), int(info.st_ino))
        if current != self._root_identity:
            raise WorkspaceStaleError("workspace root inode identity changed")
        fst = os.fstat(self._root_fd)
        if (int(fst.st_dev), int(fst.st_ino)) != self._root_identity:
            raise WorkspaceStaleError("pinned workspace root descriptor identity changed")
        return current

    def _open_dir_at(self, parent_fd: int, name: str, *, label: str) -> tuple[int, os.stat_result]:
        try:
            before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            raise WorkspacePathError(f"{label} does not exist") from exc
        except OSError as exc:
            raise WorkspacePathError(f"{label} is not accessible") from exc
        if stat.S_ISLNK(before.st_mode) or not stat.S_ISDIR(before.st_mode):
            raise WorkspaceUnsafeFileError(
                f"{label} must be a real directory, not a symlink or file"
            )
        _check_dir_stat(before, label=label)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENOENT):
                raise WorkspaceStaleError(f"{label} changed while opening") from exc
            raise WorkspaceUnsafeFileError(f"{label} could not be opened safely") from exc
        try:
            fst = os.fstat(fd)
            _check_dir_stat(fst, label=label)
            if (int(fst.st_dev), int(fst.st_ino)) != (int(before.st_dev), int(before.st_ino)):
                raise WorkspaceStaleError(f"{label} changed while opening")
            return fd, fst
        except BaseException:
            os.close(fd)
            raise

    def _open_file_at(
        self,
        parent_fd: int,
        name: str,
        *,
        label: str,
        allow_missing: bool = False,
    ) -> tuple[int | None, os.stat_result | None]:
        try:
            before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError as exc:
            if allow_missing:
                return None, None
            raise WorkspacePathError(f"{label} does not exist") from exc
        except OSError as exc:
            if allow_missing and exc.errno == errno.ENOENT:
                return None, None
            raise WorkspacePathError(f"{label} is not accessible") from exc
        if stat.S_ISLNK(before.st_mode):
            raise WorkspaceUnsafeFileError(f"{label} must not be a symlink")
        _check_file_stat(before, label=label)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOENT):
                raise WorkspaceStaleError(f"{label} changed while opening") from exc
            raise WorkspaceUnsafeFileError(f"{label} could not be opened safely") from exc
        try:
            fst = os.fstat(fd)
            _check_file_stat(fst, label=label)
            if (int(fst.st_dev), int(fst.st_ino)) != (int(before.st_dev), int(before.st_ino)):
                raise WorkspaceStaleError(f"{label} changed while opening")
            return fd, fst
        except BaseException:
            os.close(fd)
            raise

    def _open_parent_chain(
        self, parts: tuple[str, ...], *, guard: Callable[[], None] | None = None
    ) -> tuple[int, list[tuple[int, int]]]:
        """Open the directory holding the final component, recording ancestor identities."""
        self._require_open()
        self._root_identity_current()
        fd = self._dup_root()
        identities: list[tuple[int, int]] = [self._root_identity]
        try:
            for component in parts:
                _guard_or_raise(guard)
                self._root_identity_current()
                child_fd, child_stat = self._open_dir_at(fd, component, label=component)
                os.close(fd)
                fd = child_fd
                identities.append((int(child_stat.st_dev), int(child_stat.st_ino)))
            return fd, identities
        except BaseException:
            os.close(fd)
            raise

    def _trace_identities(
        self, parts: tuple[str, ...], *, guard: Callable[[], None] | None = None
    ) -> list[tuple[int, int]]:
        """Freshly traverse *parts* from the pinned root and return dir/file identities."""
        self._require_open()
        self._root_identity_current()
        fd = self._dup_root()
        identities: list[tuple[int, int]] = [self._root_identity]
        try:
            for component in parts:
                _guard_or_raise(guard)
                info = os.stat(component, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise WorkspaceStaleError("path changed to a symlink during verification")
                identities.append((int(info.st_dev), int(info.st_ino)))
                if component == parts[-1]:
                    return identities
                if not stat.S_ISDIR(info.st_mode):
                    raise WorkspaceStaleError("path parent is no longer a directory")
                child_fd, _ = self._open_dir_at(fd, component, label=component)
                os.close(fd)
                fd = child_fd
            return identities
        except FileNotFoundError as exc:
            raise WorkspaceStaleError("path disappeared during verification") from exc
        except OSError as exc:
            raise WorkspaceStaleError("path changed during verification") from exc
        finally:
            os.close(fd)

    def _verify_chain(
        self,
        parts: tuple[str, ...],
        expected_dirs: list[tuple[int, int]],
        *,
        expected_file: tuple[int, int] | None = None,
        guard: Callable[[], None] | None = None,
    ) -> None:
        if not parts:
            return
        observed = self._trace_identities(parts, guard=guard)
        observed_dirs = observed[:-1]
        if observed_dirs != expected_dirs:
            raise WorkspaceStaleError("a parent directory identity changed during access")
        if expected_file is not None and observed[-1] != expected_file:
            raise WorkspaceStaleError("the file identity changed during access")
        self._root_identity_current()

    def _read_fd_limited(
        self,
        fd: int,
        max_bytes: int,
        *,
        guard: Callable[[], None] | None = None,
    ) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            _guard_or_raise(guard)
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise WorkspaceTooLargeError(f"resource exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    def _read_raw_verified(
        self,
        parts: tuple[str, ...],
        max_bytes: int,
        *,
        guard: Callable[[], None] | None = None,
    ) -> tuple[bytes, tuple[int, int], str]:
        if not parts:
            raise WorkspacePathError("resource path must name a file")
        parent_fd, parent_chain = self._open_parent_chain(parts[:-1], guard=guard)
        try:
            file_fd, before = self._open_file_at(parent_fd, parts[-1], label=parts[-1])
            assert file_fd is not None and before is not None
            try:
                if before.st_size > max_bytes:
                    raise WorkspaceTooLargeError(f"resource exceeds {max_bytes} bytes")
                data = self._read_fd_limited(file_fd, max_bytes, guard=guard)
                after = os.fstat(file_fd)
                if (
                    int(after.st_dev),
                    int(after.st_ino),
                    int(after.st_size),
                ) != (
                    int(before.st_dev),
                    int(before.st_ino),
                    len(data),
                ):
                    raise WorkspaceStaleError("file changed while reading")
                identity = (int(before.st_dev), int(before.st_ino))
            finally:
                os.close(file_fd)
        finally:
            os.close(parent_fd)
        self._verify_chain(
            parts,
            parent_chain,
            expected_file=identity,
            guard=guard,
        )
        return data, identity, hashlib.sha256(data).hexdigest()

    def read_text(
        self,
        resource: object,
        *,
        guard: Callable[[], None] | None = None,
    ) -> WorkspaceReadResult:
        """Return verified UTF-8 text up to 32 KiB with digest and identity."""
        parts = _parse_relative_path(resource, label="resource")
        data, identity, digest = self._read_raw_verified(
            parts, self.descriptor.max_read_bytes, guard=guard
        )
        if b"\x00" in data:
            raise WorkspaceEncodingError("binary resources cannot be read as text")
        try:
            text = data.decode("utf-8", "strict")
        except UnicodeDecodeError as exc:
            raise WorkspaceEncodingError("resource is not valid UTF-8 text") from exc
        return WorkspaceReadResult(
            text=text,
            bytes=len(data),
            sha256=digest,
            ref=f"workspace:file:{digest[:24]}",
            identity=identity,
        )

    def read_raw(
        self,
        resource: object,
        *,
        max_bytes: int | None = None,
        guard: Callable[[], None] | None = None,
    ) -> tuple[bytes, tuple[int, int], str]:
        parts = _parse_relative_path(resource, label="resource")
        limit = self.descriptor.max_read_bytes if max_bytes is None else max_bytes
        if type(limit) is not int or limit < 0:
            raise WorkspacePathError("max_bytes must be a non-negative integer")
        return self._read_raw_verified(parts, limit, guard=guard)

    def probe(
        self,
        resource: object,
        *,
        guard: Callable[[], None] | None = None,
        max_bytes: int | None = None,
    ) -> WorkspaceProbe:
        """Read-only target probe used by reconciliation; never mutates state."""
        parts = _parse_relative_path(resource, label="resource")
        if not parts:
            raise WorkspacePathError("probe requires a file path")
        limit = self.descriptor.max_read_bytes if max_bytes is None else max_bytes
        self._root_identity_current()
        parent_fd, _ = self._open_parent_chain(parts[:-1], guard=guard)
        try:
            try:
                before = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                return WorkspaceProbe(
                    exists=False,
                    regular=False,
                    nlink=0,
                    dev=None,
                    ino=None,
                    size=None,
                    sha256=None,
                )
            if stat.S_ISLNK(before.st_mode):
                return WorkspaceProbe(
                    exists=True,
                    regular=False,
                    nlink=int(before.st_nlink),
                    dev=int(before.st_dev),
                    ino=int(before.st_ino),
                    size=int(before.st_size),
                    sha256=None,
                )
            if not stat.S_ISREG(before.st_mode):
                return WorkspaceProbe(
                    exists=True,
                    regular=False,
                    nlink=int(before.st_nlink),
                    dev=int(before.st_dev),
                    ino=int(before.st_ino),
                    size=int(before.st_size),
                    sha256=None,
                )
            if (
                before.st_uid != _euid()
                or before.st_nlink != 1
                or stat.S_IMODE(before.st_mode) & 0o022
            ):
                return WorkspaceProbe(
                    exists=True,
                    regular=False,
                    nlink=int(before.st_nlink),
                    dev=int(before.st_dev),
                    ino=int(before.st_ino),
                    size=int(before.st_size),
                    sha256=None,
                )
            file_fd, opened = self._open_file_at(parent_fd, parts[-1], label=parts[-1])
            assert file_fd is not None and opened is not None
            try:
                data = self._read_fd_limited(file_fd, limit, guard=guard)
                after = os.fstat(file_fd)
                if (
                    int(after.st_dev),
                    int(after.st_ino),
                    int(after.st_size),
                ) != (int(opened.st_dev), int(opened.st_ino), len(data)):
                    raise WorkspaceStaleError("file changed during probe")
                return WorkspaceProbe(
                    exists=True,
                    regular=True,
                    nlink=int(opened.st_nlink),
                    dev=int(opened.st_dev),
                    ino=int(opened.st_ino),
                    size=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            finally:
                os.close(file_fd)
        finally:
            os.close(parent_fd)

    def find_text(
        self,
        root: object,
        query: object,
        *,
        deadline_ns: int | None = None,
        guard: Callable[[], None] | None = None,
        clock_ns: Callable[[], int] | None = None,
    ) -> WorkspaceFindResult:
        """Search UTF-8 text under *root* for literal *query*, up to 20 matches."""
        if not isinstance(query, str) or not query:
            raise WorkspacePathError("search query must be non-empty text")
        if "\x00" in query:
            raise WorkspacePathError("search query must not contain NUL")
        try:
            query_bytes = query.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise WorkspacePathError("search query must be valid UTF-8") from exc
        if len(query_bytes) > 4096:
            raise WorkspacePathError("search query exceeds 4096 UTF-8 bytes")
        root_parts = _parse_relative_path(root, label="root", allow_root=True)
        self._root_identity_current()
        clock = clock_ns if clock_ns is not None else (lambda: 0)

        def check_guard() -> None:
            _guard_or_raise(guard)
            if deadline_ns is not None and clock() > deadline_ns:
                raise WorkspaceTimeoutError("workspace search deadline elapsed")

        if root_parts:
            root_fd, root_stat = self._open_dir_at_from_root(root_parts, guard=check_guard)
        else:
            root_fd = self._dup_root()
            root_stat = os.fstat(root_fd)
        self._root_identity_current()
        matches: list[WorkspaceFindMatch] = []
        truncated = False
        try:
            truncated = self._scan_directory(
                root_fd,
                root_parts,
                query,
                matches,
                limit=self.descriptor.max_find_results,
                depth=0,
                guard=check_guard,
                clock=clock,
                deadline_ns=deadline_ns,
            )
        finally:
            os.close(root_fd)
        if root_parts:
            # Verify the search root identity is still unchanged via a fresh traversal.
            self._verify_search_root(
                root_parts,
                (int(root_stat.st_dev), int(root_stat.st_ino)),
                guard=check_guard,
            )
        else:
            self._root_identity_current()
        return WorkspaceFindResult(results=tuple(matches), truncated=truncated)

    def _open_dir_at_from_root(
        self, parts: tuple[str, ...], *, guard: Callable[[], None] | None
    ) -> tuple[int, os.stat_result]:
        fd = self._dup_root()
        final_stat = os.fstat(fd)
        try:
            for component in parts:
                _guard_or_raise(guard)
                child_fd, child_stat = self._open_dir_at(fd, component, label=component)
                os.close(fd)
                fd = child_fd
                final_stat = child_stat
            return fd, final_stat
        except BaseException:
            os.close(fd)
            raise

    def _verify_search_root(
        self,
        parts: tuple[str, ...],
        expected: tuple[int, int],
        *,
        guard: Callable[[], None] | None,
    ) -> None:
        observed = self._trace_identities(parts, guard=guard)
        if observed[-1] != expected:
            raise WorkspaceStaleError("search root identity changed during scan")
        self._root_identity_current()

    def _scan_directory(
        self,
        dir_fd: int,
        rel_parts: tuple[str, ...],
        query: str,
        matches: list[WorkspaceFindMatch],
        *,
        limit: int,
        depth: int,
        guard: Callable[[], None],
        clock: Callable[[], int],
        deadline_ns: int | None,
    ) -> bool:
        if depth > MAX_FIND_DEPTH:
            return False
        guard()
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError as exc:
            raise WorkspaceError("unable to list workspace directory") from exc
        truncated = False
        for name in names:
            guard()
            if deadline_ns is not None and clock() > deadline_ns:
                raise WorkspaceTimeoutError("workspace search deadline elapsed")
            if not isinstance(name, str) or name in (".", "..") or "/" in name or "\x00" in name:
                continue
            if _has_nul_or_control(name):
                continue
            try:
                name.encode("utf-8")
            except UnicodeEncodeError:
                continue
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except (FileNotFoundError, OSError):
                continue
            if stat.S_ISLNK(info.st_mode):
                continue
            if stat.S_ISDIR(info.st_mode):
                try:
                    child_fd, child_stat = self._open_dir_at(dir_fd, name, label=name)
                except WorkspaceStaleError:
                    raise
                except WorkspaceError:
                    continue
                if (int(child_stat.st_dev), int(child_stat.st_ino)) != (
                    int(info.st_dev),
                    int(info.st_ino),
                ):
                    os.close(child_fd)
                    raise WorkspaceStaleError("directory changed during search")
                try:
                    truncated = self._scan_directory(
                        child_fd,
                        (*rel_parts, name),
                        query,
                        matches,
                        limit=limit,
                        depth=depth + 1,
                        guard=guard,
                        clock=clock,
                        deadline_ns=deadline_ns,
                    )
                finally:
                    os.close(child_fd)
                if truncated:
                    return True
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if (
                info.st_uid != _euid()
                or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & 0o022
                or info.st_size > self.descriptor.max_read_bytes
            ):
                continue
            try:
                file_fd, opened = self._open_file_at(dir_fd, name, label=name)
                assert file_fd is not None and opened is not None
            except WorkspaceStaleError:
                raise
            except WorkspaceError:
                continue
            try:
                try:
                    data = self._read_fd_limited(
                        file_fd, self.descriptor.max_read_bytes, guard=guard
                    )
                    after = os.fstat(file_fd)
                except WorkspaceTooLargeError:
                    continue
                if (
                    int(after.st_dev),
                    int(after.st_ino),
                    int(after.st_size),
                ) != (int(opened.st_dev), int(opened.st_ino), len(data)):
                    raise WorkspaceStaleError("file changed during search")
                try:
                    current = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except OSError as exc:
                    raise WorkspaceStaleError("file disappeared during search") from exc
                if (int(current.st_dev), int(current.st_ino)) != (
                    int(opened.st_dev),
                    int(opened.st_ino),
                ):
                    raise WorkspaceStaleError("file identity changed during search")
            finally:
                os.close(file_fd)
            if b"\x00" in data:
                continue
            try:
                text = data.decode("utf-8", "strict")
            except UnicodeDecodeError:
                continue
            rel_ref = "/".join((*rel_parts, name))
            for line_no, line in enumerate(text.splitlines(), start=1):
                if query in line:
                    matches.append(WorkspaceFindMatch(ref=rel_ref, line=line_no))
                    if len(matches) >= limit:
                        return True
        return truncated

    def create_draft(
        self,
        dest: object,
        body: object,
        *,
        guard: Callable[[], None] | None = None,
    ) -> WorkspaceCreateResult:
        """Create a new draft in the operator-designated draft directory only."""
        dest_parts = _parse_relative_path(dest, label="dest")
        draft_prefix = self._draft_parts
        if len(dest_parts) <= len(draft_prefix) or dest_parts[: len(draft_prefix)] != draft_prefix:
            raise WorkspacePathError(
                "drafts may only be created inside the designated draft directory"
            )
        if not isinstance(body, str):
            raise WorkspacePathError("draft body must be text")
        if "\x00" in body:
            raise WorkspaceEncodingError("draft body must not contain NUL")
        try:
            data = body.encode("utf-8", "strict")
        except UnicodeEncodeError as exc:
            raise WorkspaceEncodingError("draft body must be valid UTF-8") from exc
        if len(data) > self.descriptor.max_draft_bytes:
            raise WorkspaceTooLargeError(
                f"draft body exceeds {self.descriptor.max_draft_bytes} bytes"
            )
        self._root_identity_current()
        _guard_or_raise(guard)
        digest = hashlib.sha256(data).hexdigest()
        directory_chain: list[tuple[int, int]] = [self._root_identity]
        created_directories: list[str] = []
        parent_fd = self._dup_root()
        temp_fd: int | None = None
        temp_name: str | None = None
        temp_identity: tuple[int, int] | None = None
        temp_present = False
        temp_handled = False
        linked = False
        published: WorkspaceCreateResult | None = None

        def verify_current_parent_chain() -> None:
            self._root_identity_current()
            parent_parts = dest_parts[:-1]
            if not parent_parts:
                return
            observed = self._trace_identities(parent_parts)
            if observed != directory_chain:
                raise WorkspaceStaleError(
                    "draft parent directory identity changed before publication"
                )

        try:
            try:
                rel_parts: list[str] = []
                for component in dest_parts[:-1]:
                    rel_parts.append(component)
                    _guard_or_raise(guard)
                    self._root_identity_current()
                    existing: os.stat_result | None
                    try:
                        existing = os.stat(component, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        existing = None
                    if existing is None:
                        try:
                            os.mkdir(component, 0o700, dir_fd=parent_fd)
                        except FileExistsError:
                            pass
                        except OSError as exc:
                            raise WorkspaceError("unable to create draft directory") from exc
                        else:
                            created_directories.append("/".join(rel_parts))
                        try:
                            os.fsync(parent_fd)
                        except OSError as exc:
                            raise WorkspaceUncertainError(
                                "draft directory could not be synced"
                            ) from exc
                        try:
                            dir_fd = os.open(
                                component,
                                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                                dir_fd=parent_fd,
                            )
                        except OSError as exc:
                            raise WorkspaceStaleError(
                                "draft directory changed while creating"
                            ) from exc
                        try:
                            child_stat = os.fstat(dir_fd)
                            _check_dir_stat(child_stat, label=component)
                        except BaseException:
                            os.close(dir_fd)
                            raise
                        os.close(parent_fd)
                        parent_fd = dir_fd
                        directory_chain.append((int(child_stat.st_dev), int(child_stat.st_ino)))
                    else:
                        if stat.S_ISLNK(existing.st_mode) or not stat.S_ISDIR(existing.st_mode):
                            raise WorkspaceUnsafeFileError(
                                "draft parent must be a real directory, not a symlink or file"
                            )
                        _check_dir_stat(existing, label=component)
                        child_fd, child_stat = self._open_dir_at(
                            parent_fd, component, label=component
                        )
                        os.close(parent_fd)
                        parent_fd = child_fd
                        directory_chain.append((int(child_stat.st_dev), int(child_stat.st_ino)))
                _guard_or_raise(guard)
                verify_current_parent_chain()
                # Destination existence check is advisory: atomic link below is authoritative.
                try:
                    os.stat(dest_parts[-1], dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise WorkspaceError("unable to inspect draft destination") from exc
                else:
                    raise DraftExistsError("create-only destination already exists")

                for _ in range(8):
                    candidate = f"{_TEMP_PREFIX}{secrets.token_hex(12)}{_TEMP_SUFFIX}"
                    try:
                        temp_fd = os.open(
                            candidate,
                            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                            0o600,
                            dir_fd=parent_fd,
                        )
                        temp_name = candidate
                        break
                    except FileExistsError:
                        continue
                    except OSError as exc:
                        raise WorkspaceError("unable to create draft temporary file") from exc
                if (
                    temp_name is None or temp_fd is None
                ):  # pragma: no cover - astronomically unlikely
                    raise WorkspaceError("unable to allocate a private draft temporary file")
                temp_present = True
                initial_temp_stat = os.fstat(temp_fd)
                _check_file_stat(initial_temp_stat, label="draft temporary file")
                temp_identity = (int(initial_temp_stat.st_dev), int(initial_temp_stat.st_ino))
                os.fchmod(temp_fd, 0o600)
                view = memoryview(data)
                written = 0
                while written < len(data):
                    _guard_or_raise(guard)
                    count = os.write(temp_fd, view[written:])
                    if count <= 0:
                        raise WorkspaceError("short write creating draft")
                    written += count
                os.fsync(temp_fd)
                temp_stat = os.fstat(temp_fd)
                _check_file_stat(temp_stat, label="draft temporary file")
                if (
                    int(temp_stat.st_dev),
                    int(temp_stat.st_ino),
                ) != temp_identity or int(temp_stat.st_size) != len(data):
                    raise WorkspaceStaleError("draft temporary file identity changed")
                # Read back from the pinned temp fd so same-path bytes must match exactly.
                os.lseek(temp_fd, 0, os.SEEK_SET)
                read_back = self._read_fd_limited(temp_fd, len(data))
                if read_back != data:
                    raise WorkspaceStaleError("draft temporary file bytes changed")
                # Keep the pinned temp fd open until link/cleanup so its inode identity
                # cannot be confused with a same-bytes substituted path.

                _guard_or_raise(guard)
                verify_current_parent_chain()
                # Verify the temporary path still names the pinned temp fd inode before publication.
                try:
                    temp_path_stat = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError as exc:
                    raise WorkspaceStaleError("draft temporary path disappeared") from exc
                except OSError as exc:
                    raise WorkspaceStaleError("draft temporary path is unavailable") from exc
                if (
                    not stat.S_ISREG(temp_path_stat.st_mode)
                    or (int(temp_path_stat.st_dev), int(temp_path_stat.st_ino)) != temp_identity
                ):
                    raise WorkspaceStaleError(
                        "draft temporary path no longer names the created inode"
                    )
                # Preserve preexisting destinations: re-check absence immediately before link.
                try:
                    os.stat(dest_parts[-1], dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise WorkspaceError("unable to inspect draft destination") from exc
                else:
                    raise DraftExistsError("create-only destination already exists")
                _guard_or_raise(guard)
                # Revalidate root, current parent chain, temp identity and destination
                # immediately before publication (after the last stop/deadline guard).
                verify_current_parent_chain()
                try:
                    final_temp_stat = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError as exc:
                    raise WorkspaceStaleError("draft temporary path disappeared") from exc
                except OSError as exc:
                    raise WorkspaceStaleError("draft temporary path is unavailable") from exc
                if (
                    not stat.S_ISREG(final_temp_stat.st_mode)
                    or (int(final_temp_stat.st_dev), int(final_temp_stat.st_ino)) != temp_identity
                ):
                    raise WorkspaceStaleError(
                        "draft temporary path no longer names the created inode"
                    )
                try:
                    os.stat(dest_parts[-1], dir_fd=parent_fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    raise WorkspaceError("unable to inspect draft destination") from exc
                else:
                    raise DraftExistsError("create-only destination already exists")
                assert temp_identity is not None
                candidate_result = WorkspaceCreateResult(
                    created=True,
                    bytes=len(data),
                    receipt=f"draft:{digest[:24]}",
                    sha256=digest,
                    identity=temp_identity,
                    ref="/".join(dest_parts),
                )
                try:
                    os.link(
                        temp_name,
                        dest_parts[-1],
                        src_dir_fd=parent_fd,
                        dst_dir_fd=parent_fd,
                        follow_symlinks=False,
                    )
                    linked = True
                    published = candidate_result
                except FileExistsError as exc:
                    raise DraftExistsError("create-only destination already exists") from exc
                except OSError as exc:
                    raise WorkspaceError("unable to publish draft atomically") from exc

                assert published is not None
                assert temp_name is not None
                assert temp_fd is not None
                assert temp_identity is not None
                # Once linked, every cleanup or verification failure is an uncertain
                # published effect for independent reconciliation.
                try:
                    try:
                        cleanup_stat = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError as exc:
                        raise WorkspaceUncertainError(
                            "draft published but temporary path disappeared"
                        ) from exc
                    except OSError as exc:
                        raise WorkspaceUncertainError(
                            "draft published but temporary path could not be inspected"
                        ) from exc
                    if (
                        not stat.S_ISREG(cleanup_stat.st_mode)
                        or (int(cleanup_stat.st_dev), int(cleanup_stat.st_ino)) != temp_identity
                    ):
                        raise WorkspaceUncertainError(
                            "draft published but temporary path now belongs to a different inode"
                        )
                    try:
                        os.unlink(temp_name, dir_fd=parent_fd)
                    except OSError as exc:
                        raise WorkspaceUncertainError(
                            "draft published but temporary cleanup failed"
                        ) from exc
                    temp_handled = True
                    try:
                        os.fsync(parent_fd)
                    except OSError as exc:
                        raise WorkspaceUncertainError(
                            "draft published but directory sync failed"
                        ) from exc
                    verify_fd, verify_stat = self._open_file_at(
                        parent_fd, dest_parts[-1], label="draft"
                    )
                    assert verify_fd is not None and verify_stat is not None
                    try:
                        if (
                            int(verify_stat.st_dev),
                            int(verify_stat.st_ino),
                        ) != temp_identity:
                            raise WorkspaceStaleError(
                                "published destination identity differs from created inode"
                            )
                        if verify_stat.st_size != len(data):
                            raise WorkspaceStaleError("published draft size mismatch")
                        reopened = self._read_fd_limited(verify_fd, self.descriptor.max_draft_bytes)
                        after = os.fstat(verify_fd)
                        if (
                            int(after.st_dev),
                            int(after.st_ino),
                            int(after.st_size),
                        ) != (temp_identity[0], temp_identity[1], len(data)):
                            raise WorkspaceStaleError("published draft changed during verification")
                        if reopened != data or hashlib.sha256(reopened).hexdigest() != digest:
                            raise WorkspaceStaleError(
                                "published draft bytes differ from requested body"
                            )
                    finally:
                        os.close(verify_fd)
                except WorkspacePublishedError:
                    raise
                except BaseException as exc:
                    raise WorkspacePublishedError(
                        "draft was published but post-publication cleanup or verification failed",
                        published=published,
                    ) from exc
                os.close(parent_fd)
                parent_fd = -1
                try:
                    self._verify_chain(
                        dest_parts,
                        directory_chain,
                        expected_file=temp_identity,
                    )
                    self._root_identity_current()
                except BaseException as exc:
                    raise WorkspacePublishedError(
                        "draft was published but parent chain verification failed",
                        published=published,
                    ) from exc
                return published
            except BaseException as exc:
                if linked and published is not None:
                    if isinstance(exc, WorkspacePublishedError):
                        raise
                    raise WorkspacePublishedError(
                        "draft was published but post-publication handling failed",
                        published=published,
                    ) from exc
                cleanup_error: WorkspaceUncertainError | None = None
                if (
                    temp_present
                    and not temp_handled
                    and temp_fd is not None
                    and temp_name is not None
                    and temp_identity is not None
                    and parent_fd >= 0
                ):
                    temp_handled = True
                    try:
                        cleanup_info = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        cleanup_info = None
                    except OSError:
                        cleanup_error = WorkspaceUncertainError(
                            "draft temporary cleanup could not inspect temp path"
                        )
                        cleanup_info = None
                    if cleanup_error is None and cleanup_info is not None:
                        if (
                            not stat.S_ISREG(cleanup_info.st_mode)
                            or (
                                int(cleanup_info.st_dev),
                                int(cleanup_info.st_ino),
                            )
                            != temp_identity
                        ):
                            cleanup_error = WorkspaceUncertainError(
                                "draft temporary path belongs to a different inode and was preserved"
                            )
                        else:
                            try:
                                os.unlink(temp_name, dir_fd=parent_fd)
                            except OSError:
                                cleanup_error = WorkspaceUncertainError(
                                    "draft temporary cleanup failed"
                                )
                if cleanup_error is not None:
                    if created_directories:
                        raise WorkspacePartialSideEffectError(
                            str(cleanup_error),
                            created_directories=tuple(created_directories),
                        ) from exc
                    raise cleanup_error from exc
                if created_directories:
                    raise WorkspacePartialSideEffectError(
                        "draft directories were created before the operation stopped, failed or was refused",
                        created_directories=tuple(created_directories),
                    ) from exc
                raise
        finally:
            if temp_fd is not None:
                with contextlib.suppress(OSError):
                    os.close(temp_fd)
            if parent_fd >= 0:
                if (
                    not linked
                    and temp_present
                    and not temp_handled
                    and temp_name is not None
                    and temp_identity is not None
                ):
                    with contextlib.suppress(OSError):
                        info = os.stat(temp_name, dir_fd=parent_fd, follow_symlinks=False)
                        if (
                            stat.S_ISREG(info.st_mode)
                            and (int(info.st_dev), int(info.st_ino)) == temp_identity
                        ):
                            os.unlink(temp_name, dir_fd=parent_fd)
                with contextlib.suppress(OSError):
                    os.close(parent_fd)
