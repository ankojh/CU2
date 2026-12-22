"""Fixed fixture-only process adapter with pinned executable and process-group cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import shutil
import signal
import stat
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...contracts.errors import ContractError, ErrorCode
from ...contracts.types import JsonScalar, is_opaque_id

__all__ = [
    "ProcessAdapter",
    "ProcessConfigurationError",
    "ProcessError",
    "ProcessExecutableError",
    "ProcessExecutionError",
    "ProcessInputError",
    "ProcessOutcome",
    "ProcessOutputLimitError",
    "ProcessParameter",
    "ProcessSpec",
    "ProcessTimeoutError",
]

_PLACEHOLDER_RE = re.compile(r"^\{([A-Za-z_][A-Za-z0-9_]*)\}$")


class ProcessError(ContractError):
    """Base refusal for the fixed process adapter."""

    code = ErrorCode.REFUSAL


class ProcessConfigurationError(ProcessError):
    """The process adapter spec is not sandboxed or is malformed."""

    code = ErrorCode.REFUSAL


class ProcessExecutableError(ProcessError):
    """The pinned absolute executable identity could not be verified."""

    code = ErrorCode.REFUSAL


class ProcessInputError(ProcessError):
    """A process parameter value failed closed validation."""

    code = ErrorCode.INVALID


class ProcessTimeoutError(ProcessError):
    """The child exceeded its bounded deadline and was terminated by group."""

    code = ErrorCode.TIMEOUT

    def __init__(self, message: str, *, pgid: int) -> None:
        super().__init__(message)
        self.pgid = pgid


class ProcessOutputLimitError(ProcessError):
    """Child output exceeded the 64 KiB cap and the group was terminated."""

    code = ErrorCode.BUDGET

    def __init__(self, message: str, *, pgid: int) -> None:
        super().__init__(message)
        self.pgid = pgid


class ProcessExecutionError(ProcessError):
    """The process could not be spawned or produced invalid output."""

    code = ErrorCode.UNAVAILABLE


@dataclass(frozen=True)
class ProcessParameter:
    """One validated value bound into a fixed argv template as a separate argument."""

    name: str
    kind: str = "text"
    max_bytes: int = 1024
    pattern: str | None = None

    def __post_init__(self) -> None:
        if not is_opaque_id(self.name):
            raise ProcessConfigurationError("process parameter name must be an opaque id")
        if self.kind not in ("text", "int"):
            raise ProcessConfigurationError("process parameter kind must be text or int")
        if type(self.max_bytes) is not int or self.max_bytes <= 0 or self.max_bytes > 4096:
            raise ProcessConfigurationError("process parameter max_bytes must be in 1..4096")
        if self.pattern is not None:
            if not isinstance(self.pattern, str):
                raise ProcessConfigurationError("process parameter pattern must be a string")
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ProcessConfigurationError("process parameter pattern is invalid") from exc


def _pin_executable(executable: Path) -> tuple[Path, tuple[int, int, int, int], str]:
    if not isinstance(executable, Path) or not executable.is_absolute():
        raise ProcessConfigurationError("process executable must be an absolute path")
    if "\x00" in str(executable):
        raise ProcessConfigurationError("process executable contains NUL")
    normalized = Path(os.path.normpath(str(executable)))
    try:
        info = os.stat(normalized)
    except OSError as exc:
        raise ProcessConfigurationError("process executable is unavailable") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ProcessConfigurationError("process executable must be a regular file")
    if not (stat.S_IMODE(info.st_mode) & 0o111) or not os.access(normalized, os.X_OK):
        raise ProcessConfigurationError("process executable is not executable")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(normalized, flags)
    except OSError as exc:
        raise ProcessConfigurationError("process executable could not be opened safely") from exc
    try:
        opened = os.fstat(fd)
        if (int(opened.st_dev), int(opened.st_ino)) != (int(info.st_dev), int(info.st_ino)):
            raise ProcessConfigurationError("process executable identity changed while pinning")
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        identity = (
            int(opened.st_dev),
            int(opened.st_ino),
            int(opened.st_size),
            int(opened.st_mtime_ns),
        )
        return normalized, identity, digest.hexdigest()
    finally:
        os.close(fd)


@dataclass(frozen=True)
class ProcessSpec:
    """Immutable fixed binary, fixed argv template and validated parameter schema."""

    operation_id: str
    executable: Path
    argv_template: tuple[str, ...]
    parameters: tuple[ProcessParameter, ...]
    sandbox_root: Path
    timeout_ms: int = 2000
    max_output_bytes: int = 65536
    pinned_executable: Path = field(default=Path(), init=False, repr=False)
    executable_identity: tuple[int, int, int, int] = field(
        default=(0, 0, 0, 0), init=False, repr=False
    )
    executable_sha256: str = field(default="", init=False, repr=False)

    def __post_init__(self) -> None:
        if not is_opaque_id(self.operation_id):
            raise ProcessConfigurationError("process operation id must be an opaque id")
        if type(self.timeout_ms) is not int or not (1 <= self.timeout_ms <= 2000):
            raise ProcessConfigurationError("process timeout_ms must be in 1..2000")
        if type(self.max_output_bytes) is not int or not (1 <= self.max_output_bytes <= 65536):
            raise ProcessConfigurationError("process max_output_bytes must be in 1..65536")
        if not isinstance(self.argv_template, (tuple, list)) or not self.argv_template:
            raise ProcessConfigurationError("process argv_template must be a non-empty tuple")
        template = tuple(str(part) for part in self.argv_template)
        if any("\x00" in part for part in template):
            raise ProcessConfigurationError("process argv_template must not contain NUL")
        if not isinstance(self.parameters, (tuple, list)):
            raise ProcessConfigurationError("process parameters must be a tuple")
        parameters = tuple(self.parameters)
        if any(not isinstance(param, ProcessParameter) for param in parameters):
            raise ProcessConfigurationError("process parameters must be ProcessParameter entries")
        names = [param.name for param in parameters]
        if len(set(names)) != len(names):
            raise ProcessConfigurationError("process parameter names must be unique")
        placeholders: list[str] = []
        for token in template:
            match = _PLACEHOLDER_RE.fullmatch(token)
            if match is not None:
                placeholders.append(match.group(1))
            elif token.startswith("{") and token.endswith("}"):
                raise ProcessConfigurationError(
                    "process placeholders must occupy an entire argv element"
                )
        if sorted(placeholders) != sorted(names):
            raise ProcessConfigurationError(
                "process argv_template must reference every declared parameter exactly once"
            )
        if not isinstance(self.sandbox_root, Path) or not self.sandbox_root.is_absolute():
            raise ProcessConfigurationError("process sandbox_root must be an absolute path")
        try:
            sandbox = self.sandbox_root.resolve(strict=True)
            info = os.stat(sandbox, follow_symlinks=False)
        except OSError as exc:
            raise ProcessConfigurationError("process sandbox_root is unavailable") from exc
        if not stat.S_ISDIR(info.st_mode):
            raise ProcessConfigurationError("process sandbox_root must be a directory")
        if hasattr(os, "geteuid") and info.st_uid != os.geteuid():
            raise ProcessConfigurationError("process sandbox_root must be owned by this user")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ProcessConfigurationError(
                "process sandbox_root must not be group/world accessible"
            )
        object.__setattr__(self, "sandbox_root", sandbox)
        object.__setattr__(self, "argv_template", template)
        object.__setattr__(self, "parameters", parameters)
        resolved, identity, digest = _pin_executable(Path(self.executable))
        object.__setattr__(self, "executable", resolved)
        object.__setattr__(self, "pinned_executable", resolved)
        object.__setattr__(self, "executable_identity", identity)
        object.__setattr__(self, "executable_sha256", digest)


@dataclass(frozen=True)
class ProcessOutcome:
    stdout: str
    stderr: str
    returncode: int
    output_bytes: int


def _child_environment(private_cwd: Path) -> dict[str, str]:
    """Only fixed non-secret values; nothing is inherited from the parent environment."""
    return {
        "HOME": str(private_cwd),
        "TMPDIR": str(private_cwd),
        "TMP": str(private_cwd),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


class ProcessAdapter:
    """Fixed, sandboxed fixture process invocation with bounded output and cleanup."""

    def __init__(self, spec: ProcessSpec) -> None:
        if not isinstance(spec, ProcessSpec):
            raise ProcessConfigurationError("ProcessAdapter requires a ProcessSpec")
        self.spec = spec

    def _verify_executable(self) -> None:
        try:
            info = os.stat(self.spec.executable)
        except OSError as exc:
            raise ProcessExecutableError("pinned process executable disappeared") from exc
        identity = (
            int(info.st_dev),
            int(info.st_ino),
            int(info.st_size),
            int(info.st_mtime_ns),
        )
        if not stat.S_ISREG(info.st_mode):
            raise ProcessExecutableError("pinned process executable is no longer a regular file")
        if identity != self.spec.executable_identity:
            raise ProcessExecutableError("pinned process executable metadata changed")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.spec.executable, flags)
        except OSError as exc:
            raise ProcessExecutableError("pinned process executable could not be opened") from exc
        try:
            opened = os.fstat(fd)
            if (int(opened.st_dev), int(opened.st_ino)) != (
                int(info.st_dev),
                int(info.st_ino),
            ):
                raise ProcessExecutableError("pinned process executable changed while verifying")
            digest = hashlib.sha256()
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                digest.update(chunk)
            if digest.hexdigest() != self.spec.executable_sha256:
                raise ProcessExecutableError("pinned process executable digest changed")
        finally:
            os.close(fd)

    def _verify_sandbox_root(self) -> Path:
        try:
            resolved = self.spec.sandbox_root.resolve(strict=True)
            info = os.stat(resolved, follow_symlinks=False)
        except OSError as exc:
            raise ProcessConfigurationError("process sandbox root disappeared") from exc
        if (
            not stat.S_ISDIR(info.st_mode)
            or resolved != self.spec.sandbox_root
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise ProcessConfigurationError("process sandbox root identity changed")
        return resolved

    def _validate_bindings(
        self, operation_id: str, bindings: Mapping[str, JsonScalar]
    ) -> dict[str, str]:
        if operation_id != self.spec.operation_id:
            raise ProcessConfigurationError("process operation id is not this fixed adapter")
        if not isinstance(bindings, Mapping):
            raise ProcessInputError("process bindings must be a mapping")
        names = {param.name for param in self.spec.parameters}
        if set(bindings) != names:
            raise ProcessInputError("process bindings must match the fixed parameters")
        values: dict[str, str] = {}
        for param in self.spec.parameters:
            value = bindings[param.name]
            if param.kind == "int":
                if type(value) is not int:
                    raise ProcessInputError("process int parameter must be an integer")
                rendered = str(value)
            else:
                if type(value) is not str:
                    raise ProcessInputError("process text parameter must be a string")
                if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                    raise ProcessInputError(
                        "process text parameter must not contain control characters"
                    )
                try:
                    encoded = value.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise ProcessInputError("process text parameter must be valid UTF-8") from exc
                if len(encoded) > param.max_bytes:
                    raise ProcessInputError("process text parameter exceeds its byte limit")
                if param.pattern is not None and re.fullmatch(param.pattern, value) is None:
                    raise ProcessInputError("process text parameter does not match its pattern")
                rendered = value
            values[param.name] = rendered
        return values

    def _render_argv(self, values: Mapping[str, str]) -> list[str]:
        rendered: list[str] = []
        for token in self.spec.argv_template:
            match = _PLACEHOLDER_RE.fullmatch(token)
            if match is not None:
                rendered.append(values[match.group(1)])
            else:
                rendered.append(token)
        return rendered

    async def _terminate_group(self, proc: asyncio.subprocess.Process, pgid: int) -> None:
        if proc.returncode is None:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(pgid, sig)
                except ProcessLookupError:
                    break
                except PermissionError:
                    pass
                if sig == signal.SIGTERM:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=0.2)
                        break
                    except TimeoutError:
                        continue
        # Sweep any descendants that survived the leader in the same process group.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def invoke(
        self,
        operation_id: str,
        bindings: Mapping[str, JsonScalar],
        *,
        guard: Callable[[], None] | None = None,
        deadline_ns: int | None = None,
        clock_ns: Callable[[], int] | None = None,
    ) -> ProcessOutcome:
        """Run the pinned executable with separate validated argv elements."""
        self._verify_sandbox_root()
        self._verify_executable()
        values = self._validate_bindings(operation_id, bindings)
        argv = self._render_argv(values)
        clock = clock_ns if clock_ns is not None else time.monotonic_ns
        timeout_s = self.spec.timeout_ms / 1000.0
        if deadline_ns is not None:
            remaining = (deadline_ns - int(clock())) / 1_000_000_000.0
            if remaining <= 0:
                raise ProcessTimeoutError("process deadline elapsed before launch", pgid=0)
            timeout_s = min(timeout_s, remaining)
        if guard is not None:
            guard()
        private_dir: Path | None = None
        proc: asyncio.subprocess.Process | None = None
        pgid = 0
        stdout_task: asyncio.Task[bytes] | None = None
        stderr_task: asyncio.Task[bytes] | None = None
        wait_task: asyncio.Task[int] | None = None
        try:
            private_dir = Path(
                tempfile.mkdtemp(prefix="deskagent-process-", dir=str(self.spec.sandbox_root))
            )
            os.chmod(private_dir, 0o700)
            child_env = _child_environment(private_dir)
            try:
                proc = await asyncio.create_subprocess_exec(
                    str(self.spec.executable),
                    *argv,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(private_dir),
                    env=child_env,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as exc:
                raise ProcessExecutionError(
                    "fixed process executable could not be spawned"
                ) from exc
            pgid = proc.pid
            assert proc.stdout is not None and proc.stderr is not None
            budget = [self.spec.max_output_bytes]

            async def read_capped(stream: asyncio.StreamReader) -> bytes:
                chunks: list[bytes] = []
                while True:
                    chunk = await stream.read(4096)
                    if not chunk:
                        break
                    budget[0] -= len(chunk)
                    if budget[0] < 0:
                        raise ProcessOutputLimitError(
                            "child output exceeded the 64 KiB cap", pgid=pgid
                        )
                    chunks.append(chunk)
                return b"".join(chunks)

            stdout_task = asyncio.create_task(read_capped(proc.stdout))
            stderr_task = asyncio.create_task(read_capped(proc.stderr))
            wait_task = asyncio.create_task(proc.wait())
            started = time.monotonic()
            tasks: set[asyncio.Task[Any]] = {stdout_task, stderr_task, wait_task}
            while True:
                if guard is not None:
                    guard()
                if time.monotonic() - started > timeout_s:
                    raise ProcessTimeoutError("child exceeded its process deadline", pgid=pgid)
                done, _pending = await asyncio.wait(
                    tasks, timeout=0.02, return_when=asyncio.FIRST_COMPLETED
                )
                for completed in done:
                    if completed is not wait_task and completed.done():
                        task_exc = completed.exception()
                        if task_exc is not None:
                            raise task_exc
                if all(item.done() for item in tasks):
                    if stdout_task.exception() is not None:
                        raise stdout_task.exception()  # type: ignore[misc]
                    if stderr_task.exception() is not None:
                        raise stderr_task.exception()  # type: ignore[misc]
                    stdout_bytes = stdout_task.result()
                    stderr_bytes = stderr_task.result()
                    returncode = wait_task.result()
                    try:
                        stdout = stdout_bytes.decode("utf-8", "strict")
                        stderr = stderr_bytes.decode("utf-8", "strict")
                    except UnicodeDecodeError as decode_exc:
                        raise ProcessExecutionError(
                            "child output was not valid UTF-8"
                        ) from decode_exc
                    return ProcessOutcome(
                        stdout=stdout,
                        stderr=stderr,
                        returncode=int(returncode),
                        output_bytes=len(stdout_bytes) + len(stderr_bytes),
                    )
        except BaseException:
            if proc is not None and pgid:
                await self._terminate_group(proc, pgid)
            cleanup_tasks: tuple[asyncio.Task[Any] | None, ...] = (
                stdout_task,
                stderr_task,
                wait_task,
            )
            for cleanup_task in cleanup_tasks:
                if cleanup_task is not None and not cleanup_task.done():
                    cleanup_task.cancel()
            for cleanup_task in cleanup_tasks:
                if cleanup_task is not None:
                    with contextlib.suppress(BaseException):
                        await cleanup_task
            raise
        finally:
            if private_dir is not None:
                shutil.rmtree(private_dir, ignore_errors=True)
