"""Official locked MCP Python SDK adapter over stdio for the fixture server.

Only the pinned ``orders.lookup(id:int)`` tool is mapped to a read-only local
operation.  The adapter validates the absolute executable identity and the
approved argv template, initializes once per connection, pins the
``tools/list`` schemas against the local manifest digest, validates
``structuredContent``/``isError`` itself and discards all server prose.  On a
timeout it closes the transport and stops the server process group; reads may
be retried at most once.  Server-initiated sampling, elicitation and roots are
never advertised and are declined by the SDK's default callbacks; a tool-list
change notification invalidates the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import importlib.metadata
import os
import shutil
import signal
import stat
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema  # type: ignore[import-untyped]
from jsonschema import Draft202012Validator

from ...contracts.errors import ContractError, ErrorCode, StopRequested
from ...contracts.types import JsonScalar, is_opaque_id
from .registry import (
    PINNED_MCP_SDK,
    canonical_digest,
    canonical_json_bytes,
    mcp_schema_digest,
    thaw,
)

__all__ = [
    "MCPClient",
    "MCPConfigurationError",
    "MCPError",
    "MCPExecutableError",
    "MCPSchemaDriftError",
    "MCPServerSpec",
    "MCPTimeoutError",
    "MCPToolError",
    "MCPValidationError",
]

_ALLOWED_TOOL = "orders.lookup"
MCP_STARTUP_TIMEOUT_MS = 5000


def _flatten_exceptions(exc: BaseException) -> list[BaseException]:
    if isinstance(exc, BaseExceptionGroup):
        leaves: list[BaseException] = []
        for child in exc.exceptions:
            leaves.extend(_flatten_exceptions(child))
        return leaves
    return [exc]


def _preferred_exception(exc: BaseException) -> BaseException:
    leaves = _flatten_exceptions(exc)
    for leaf in leaves:
        if isinstance(leaf, (StopRequested, MCPError, ContractError)):
            return leaf
    for leaf in leaves:
        if isinstance(leaf, Exception):
            return leaf
    return exc


class MCPError(ContractError):
    """Base refusal for the restricted MCP adapter."""

    code = ErrorCode.REFUSAL


class MCPConfigurationError(MCPError):
    """The MCP server spec, sandbox, executable or SDK pin is invalid."""

    code = ErrorCode.REFUSAL


class MCPExecutableError(MCPConfigurationError):
    """The pinned executable or approved arguments failed identity validation."""


class MCPSchemaDriftError(MCPError):
    """tools/list schemas or the tool list changed from the local manifest."""

    code = ErrorCode.MISMATCH


class MCPToolError(MCPError):
    """The server reported isError or a protocol-level tool failure."""

    code = ErrorCode.REFUSAL


class MCPValidationError(MCPError):
    """structuredContent was missing or did not satisfy the closed schema."""

    code = ErrorCode.INVALID


class MCPTimeoutError(MCPError):
    """The MCP call timed out and its transport was closed."""

    code = ErrorCode.TIMEOUT


def _pin_executable(executable: Path) -> tuple[Path, tuple[int, int, int, int], str]:
    if not isinstance(executable, Path) or not executable.is_absolute():
        raise MCPConfigurationError("MCP executable must be an absolute path")
    if "\x00" in str(executable):
        raise MCPConfigurationError("MCP executable contains NUL")
    normalized = Path(os.path.normpath(str(executable)))
    try:
        info = os.stat(normalized)
    except OSError as exc:
        raise MCPConfigurationError("MCP executable is unavailable") from exc
    if not stat.S_ISREG(info.st_mode):
        raise MCPConfigurationError("MCP executable must be a regular file")
    if not (stat.S_IMODE(info.st_mode) & 0o111) or not os.access(normalized, os.X_OK):
        raise MCPConfigurationError("MCP executable is not executable")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(normalized, flags)
    except OSError as exc:
        raise MCPConfigurationError("MCP executable could not be opened safely") from exc
    try:
        opened = os.fstat(fd)
        if (int(opened.st_dev), int(opened.st_ino)) != (int(info.st_dev), int(info.st_ino)):
            raise MCPConfigurationError("MCP executable identity changed while pinning")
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
class MCPServerSpec:
    """Immutable approved server command, sandbox root and pinned schema manifest."""

    server_id: str
    executable: Path
    approved_args: tuple[str, ...]
    sandbox_root: Path
    sdk_version: str
    schema_manifest: Mapping[str, Mapping[str, Any]]
    schema_sha256: str
    timeout_ms: int = 2000
    max_output_bytes: int = 16384
    pinned_executable: Path = field(default=Path(), init=False, repr=False)
    executable_identity: tuple[int, int, int, int] = field(
        default=(0, 0, 0, 0), init=False, repr=False
    )
    executable_sha256: str = field(default="", init=False, repr=False)
    approved_args_sha256: str = field(default="", init=False, repr=False)

    def __post_init__(self) -> None:
        if not is_opaque_id(self.server_id):
            raise MCPConfigurationError("MCP server id must be an opaque identifier")
        if not isinstance(self.approved_args, (tuple, list)):
            raise MCPConfigurationError("MCP approved_args must be a tuple")
        args = tuple(self.approved_args)
        if any(not isinstance(arg, str) for arg in args):
            raise MCPConfigurationError("MCP approved_args must contain strings")
        if any("\x00" in arg or "\n" in arg or "\r" in arg for arg in args):
            raise MCPConfigurationError("MCP approved_args must not contain NUL or newlines")
        if any(len(arg.encode("utf-8")) > 4096 for arg in args):
            raise MCPConfigurationError("MCP approved argument exceeds its byte limit")
        if type(self.timeout_ms) is not int or not (1 <= self.timeout_ms <= 2000):
            raise MCPConfigurationError("MCP timeout_ms must be in 1..2000")
        if type(self.max_output_bytes) is not int or not (1 <= self.max_output_bytes <= 65536):
            raise MCPConfigurationError("MCP max_output_bytes must be in 1..65536")
        if self.sdk_version != PINNED_MCP_SDK:
            raise MCPConfigurationError("MCP SDK version is not the pinned version")
        if _ALLOWED_TOOL not in self.schema_manifest:
            raise MCPConfigurationError("MCP schema manifest is missing orders.lookup")
        computed = mcp_schema_digest(self.schema_manifest)
        if computed != self.schema_sha256:
            raise MCPConfigurationError("MCP schema digest does not match the local manifest")
        if not isinstance(self.sandbox_root, Path) or not self.sandbox_root.is_absolute():
            raise MCPConfigurationError("MCP sandbox_root must be an absolute path")
        try:
            sandbox = self.sandbox_root.resolve(strict=True)
            info = os.stat(sandbox, follow_symlinks=False)
        except OSError as exc:
            raise MCPConfigurationError("MCP sandbox_root is unavailable") from exc
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) & 0o077
        ):
            raise MCPConfigurationError("MCP sandbox_root must be an owner-only directory")
        object.__setattr__(self, "sandbox_root", sandbox)
        object.__setattr__(self, "approved_args", args)
        object.__setattr__(
            self,
            "approved_args_sha256",
            hashlib.sha256("\x00".join(args).encode("utf-8")).hexdigest(),
        )
        resolved, identity, digest = _pin_executable(Path(self.executable))
        object.__setattr__(self, "executable", resolved)
        object.__setattr__(self, "pinned_executable", resolved)
        object.__setattr__(self, "executable_identity", identity)
        object.__setattr__(self, "executable_sha256", digest)


def _check_pinned_sdk(expected: str) -> None:
    if expected != PINNED_MCP_SDK:
        raise MCPConfigurationError("MCP SDK pin does not match adapter")
    try:
        installed = importlib.metadata.version("mcp")
        types_installed = importlib.metadata.version("mcp-types")
    except importlib.metadata.PackageNotFoundError as exc:
        raise MCPConfigurationError("official MCP Python SDK is not installed") from exc
    if installed != PINNED_MCP_SDK or types_installed != PINNED_MCP_SDK:
        raise MCPConfigurationError("installed MCP SDK differs from the pinned version")


class _CloseConnection(Exception):
    """Internal signal to close the transport after an error, timeout or stop."""


@dataclass
class _Command:
    name: str
    arguments: dict[str, Any]
    deadline_ns: int
    guard: Callable[[], None]
    clock_ns: Callable[[], int]
    future: asyncio.Future[Any]


class _MCPConnection:
    """Connection owner task; all SDK contexts enter and exit in this one task."""

    def __init__(self, spec: MCPServerSpec, *, on_tool_list_changed: Callable[[], None]) -> None:
        self.spec = spec
        self._on_tool_list_changed = on_tool_list_changed
        self._commands: asyncio.Queue[_Command | None] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._closed = False
        self._tool_list_changed = False

    @property
    def tool_list_changed(self) -> bool:
        return self._tool_list_changed

    @property
    def alive(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(
        self,
        *,
        deadline_ns: int,
        guard: Callable[[], None],
        clock_ns: Callable[[], int] | None = None,
    ) -> None:
        self._task = asyncio.create_task(self._owner(deadline_ns, guard, clock_ns))
        try:
            await self._ready
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        task = self._task
        if task is None:
            return
        if not task.done():
            with contextlib.suppress(Exception):
                self._commands.put_nowait(None)
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
        else:
            with contextlib.suppress(BaseException):
                await task

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        deadline_ns: int,
        guard: Callable[[], None],
        clock_ns: Callable[[], int],
    ) -> Any:
        if not self.alive or self._closed:
            raise MCPError("MCP connection is not available")
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        command = _Command(
            name=name,
            arguments=dict(arguments),
            deadline_ns=deadline_ns,
            guard=guard,
            clock_ns=clock_ns,
            future=future,
        )
        await self._commands.put(command)
        return await future

    async def _terminate_process_group(self, proc: asyncio.subprocess.Process, pgid: int) -> None:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pgid, signal.SIGTERM)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=0.2)
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=2.0)
        if proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()

    async def _owner(
        self,
        startup_deadline: int,
        startup_guard: Callable[[], None],
        startup_clock: Callable[[], int] | None,
    ) -> None:
        pending: asyncio.Future[Any] | None = None
        pending_exc: BaseException | None = None
        private_dir: Path | None = None
        proc: asyncio.subprocess.Process | None = None
        reader_task: asyncio.Task[Any] | None = None
        writer_task: asyncio.Task[Any] | None = None
        write_send: Any = None
        read_recv: Any = None
        try:
            import anyio
            import mcp_types as types
            from mcp.client.session import ClientSession
            from mcp.shared.message import SessionMessage

            async def message_handler(message: Any) -> None:
                if isinstance(message, types.ToolListChangedNotification):
                    self._tool_list_changed = True
                    self._on_tool_list_changed()

            private_dir = Path(
                tempfile.mkdtemp(prefix="deskagent-mcp-", dir=str(self.spec.sandbox_root))
            )
            os.chmod(private_dir, 0o700)
            child_env = {
                "HOME": str(private_dir),
                "TMPDIR": str(private_dir),
                "TMP": str(private_dir),
                "PATH": "/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "USER": "deskagent",
                "LOGNAME": "deskagent",
                "SHELL": "/bin/sh",
                "TERM": "dumb",
            }
            try:
                proc = await asyncio.create_subprocess_exec(
                    str(self.spec.executable),
                    *self.spec.approved_args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    cwd=str(private_dir),
                    env=child_env,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as exc:
                raise MCPConfigurationError("MCP fixture process could not be spawned") from exc
            assert proc.stdout is not None and proc.stdin is not None
            read_send, read_recv = anyio.create_memory_object_stream[SessionMessage | Exception](0)
            write_send, write_recv = anyio.create_memory_object_stream[SessionMessage](0)

            async def stdout_reader() -> None:
                assert proc is not None and proc.stdout is not None
                try:
                    async with read_send:
                        while True:
                            line = await proc.stdout.readline()
                            if not line:
                                break
                            try:
                                message = types.jsonrpc_message_adapter.validate_json(
                                    line, by_name=False
                                )
                            except Exception as parse_exc:
                                await read_send.send(parse_exc)
                                continue
                            await read_send.send(SessionMessage(message))
                except (anyio.ClosedResourceError, anyio.BrokenResourceError, OSError):
                    pass

            async def stdin_writer() -> None:
                assert proc is not None and proc.stdin is not None
                try:
                    async with write_recv:
                        async for session_message in write_recv:
                            payload = (
                                session_message.message.model_dump_json(
                                    by_alias=True, exclude_unset=True
                                )
                                + "\n"
                            ).encode("utf-8", "strict")
                            proc.stdin.write(payload)
                            await proc.stdin.drain()
                except (
                    anyio.ClosedResourceError,
                    anyio.BrokenResourceError,
                    ConnectionError,
                    OSError,
                    ValueError,
                ):
                    pass

            reader_task = asyncio.create_task(stdout_reader())
            writer_task = asyncio.create_task(stdin_writer())
            startup_clock_ns = startup_clock if startup_clock is not None else time.monotonic_ns
            async with ClientSession(
                read_recv,
                write_send,
                message_handler=message_handler,
                validate_tool_results=False,
            ) as session:
                await self._await_limited(
                    session.initialize(),
                    deadline_ns=startup_deadline,
                    guard=startup_guard,
                    clock_ns=startup_clock_ns,
                )
                listed = await self._await_limited(
                    session.list_tools(),
                    deadline_ns=startup_deadline,
                    guard=startup_guard,
                    clock_ns=startup_clock_ns,
                )
                self._verify_tools_listing(listed)
                if not self._ready.done():
                    self._ready.set_result(None)
                while True:
                    command = await self._commands.get()
                    if command is None:
                        break
                    pending = command.future
                    pending_exc = None
                    try:
                        result = await self._call_limited(session, command)
                    except BaseException as exc:
                        pending_exc = exc
                        raise _CloseConnection() from exc
                    if self._tool_list_changed:
                        pending_exc = MCPSchemaDriftError(
                            "server sent a tool-list-changed notification"
                        )
                        raise _CloseConnection() from pending_exc
                    if not pending.done():
                        pending.set_result(result)
                    pending = None
        except BaseException as exc:
            leaves = _flatten_exceptions(exc)
            close_only = all(isinstance(leaf, _CloseConnection) for leaf in leaves)
            if not close_only:
                normalized = _preferred_exception(exc)
                if not self._ready.done():
                    self._ready.set_exception(normalized)
                if pending is not None and not pending.done():
                    pending.set_exception(normalized)
                    pending = None
        finally:
            if write_send is not None:
                with contextlib.suppress(Exception):
                    write_send.close()
            if read_recv is not None:
                with contextlib.suppress(Exception):
                    read_recv.close()
            for task in (reader_task, writer_task):
                if task is not None and not task.done():
                    task.cancel()
            if proc is not None:
                await self._terminate_process_group(proc, proc.pid)
            for task in (reader_task, writer_task):
                if task is not None:
                    with contextlib.suppress(BaseException):
                        await task
            if private_dir is not None:
                shutil.rmtree(private_dir, ignore_errors=True)
            if not self._ready.done():
                self._ready.set_exception(MCPError("MCP connection closed during setup"))
            if pending is not None and not pending.done():
                pending.set_exception(
                    pending_exc or MCPError("MCP connection closed before completing the call")
                )

    async def _await_limited(
        self,
        coro: Any,
        *,
        deadline_ns: int,
        guard: Callable[[], None],
        clock_ns: Callable[[], int],
    ) -> Any:
        task = asyncio.create_task(coro)
        try:
            while True:
                guard()
                remaining_ns = deadline_ns - int(clock_ns())
                if remaining_ns <= 0:
                    raise MCPTimeoutError("MCP request deadline elapsed")
                done, _ = await asyncio.wait(
                    {task}, timeout=min(0.02, max(0.001, remaining_ns / 1_000_000_000))
                )
                if task in done:
                    return await task
        except BaseException:
            if not task.done():
                task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise

    async def _call_limited(self, session: Any, command: _Command) -> Any:
        task = asyncio.create_task(session.call_tool(command.name, command.arguments))
        try:
            while True:
                command.guard()
                remaining_ns = command.deadline_ns - int(command.clock_ns())
                if remaining_ns <= 0:
                    raise MCPTimeoutError("MCP call exceeded its deadline")
                done, _ = await asyncio.wait(
                    {task}, timeout=min(0.02, max(0.001, remaining_ns / 1_000_000_000))
                )
                if task in done:
                    return await task
        except BaseException:
            if not task.done():
                task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise

    def _verify_tools_listing(self, listed: Any) -> None:
        import mcp_types as types

        tools = getattr(listed, "tools", None)
        if not isinstance(tools, list):
            raise MCPSchemaDriftError("tools/list did not return a tool array")
        if len(tools) != 1:
            raise MCPSchemaDriftError("unexpected tool list size")
        tool = tools[0]
        if not isinstance(tool, types.Tool):
            raise MCPSchemaDriftError("tools/list contained an invalid tool entry")
        if tool.name != _ALLOWED_TOOL:
            raise MCPSchemaDriftError("tools/list tool name drifted from the local manifest")
        input_schema = getattr(tool, "input_schema", None)
        output_schema = getattr(tool, "output_schema", None)
        if not isinstance(input_schema, Mapping) or not isinstance(output_schema, Mapping):
            raise MCPSchemaDriftError("tools/list omitted input or output schema")
        normalized_input = thaw(input_schema)
        normalized_output = thaw(output_schema)
        observed = canonical_digest(
            {
                "tools": [
                    {
                        "name": tool.name,
                        "inputSchema": normalized_input,
                        "outputSchema": normalized_output,
                    }
                ]
            }
        )
        if observed != self.spec.schema_sha256:
            raise MCPSchemaDriftError("tools/list schema digest changed from local manifest")
        expected_entry = self.spec.schema_manifest.get(_ALLOWED_TOOL)
        if expected_entry is None:
            raise MCPSchemaDriftError("local manifest has no entry for orders.lookup")
        if canonical_digest(normalized_input) != canonical_digest(
            thaw(expected_entry["input_schema"])
        ):
            raise MCPSchemaDriftError("tools/list input schema drifted")
        if canonical_digest(normalized_output) != canonical_digest(
            thaw(expected_entry["output_schema"])
        ):
            raise MCPSchemaDriftError("tools/list output schema drifted")


class MCPClient:
    """Restricted MCP client mapped only to orders.lookup for reads."""

    def __init__(self, spec: MCPServerSpec) -> None:
        if not isinstance(spec, MCPServerSpec):
            raise MCPConfigurationError("MCPClient requires an MCPServerSpec")
        self.spec = spec
        self._connection: _MCPConnection | None = None
        self._lock = asyncio.Lock()
        self._tool_list_changed = False
        self.attempt_count = 0

    def _verify_sdk(self) -> None:
        _check_pinned_sdk(self.spec.sdk_version)

    def _verify_executable(self) -> None:
        try:
            info = os.stat(self.spec.executable)
        except OSError as exc:
            raise MCPExecutableError("pinned MCP executable disappeared") from exc
        if not stat.S_ISREG(info.st_mode):
            raise MCPExecutableError("pinned MCP executable is no longer a regular file")
        identity = (
            int(info.st_dev),
            int(info.st_ino),
            int(info.st_size),
            int(info.st_mtime_ns),
        )
        if identity != self.spec.executable_identity:
            raise MCPExecutableError("pinned MCP executable metadata changed")
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(self.spec.executable, flags)
        except OSError as exc:
            raise MCPExecutableError("pinned MCP executable could not be opened") from exc
        try:
            opened = os.fstat(fd)
            if (int(opened.st_dev), int(opened.st_ino)) != (
                int(info.st_dev),
                int(info.st_ino),
            ):
                raise MCPExecutableError("pinned MCP executable changed while verifying")
            digest = hashlib.sha256()
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                digest.update(chunk)
            if digest.hexdigest() != self.spec.executable_sha256:
                raise MCPExecutableError("pinned MCP executable digest changed")
        finally:
            os.close(fd)
        if (
            hashlib.sha256("\x00".join(self.spec.approved_args).encode("utf-8")).hexdigest()
            != self.spec.approved_args_sha256
        ):
            raise MCPExecutableError("approved MCP arguments changed at runtime")

    def _validate_bindings(
        self, operation_id: str, bindings: Mapping[str, JsonScalar]
    ) -> dict[str, Any]:
        if operation_id != _ALLOWED_TOOL:
            raise MCPToolError("only orders.lookup is mapped to an authorized read")
        if not isinstance(bindings, Mapping) or set(bindings) != {"id"}:
            raise MCPValidationError("orders.lookup requires exactly an integer id binding")
        value = bindings["id"]
        if type(value) is not int or value < 1 or value > 2147483647:
            raise MCPValidationError("orders.lookup id must be a positive integer")
        entry = self.spec.schema_manifest[_ALLOWED_TOOL]
        schema = thaw(entry["input_schema"])
        try:
            Draft202012Validator(schema).validate({"id": value})
        except jsonschema.ValidationError as exc:
            raise MCPValidationError("orders.lookup input failed its pinned schema") from exc
        return {"id": value}

    def _validate_output(self, result: Any) -> dict[str, JsonScalar]:
        import mcp_types as types

        if not isinstance(result, types.CallToolResult):
            raise MCPValidationError("MCP server returned an unexpected result type")
        if bool(result.is_error):
            raise MCPToolError("MCP tool returned isError=true; server prose was discarded")
        structured = result.structured_content
        if not isinstance(structured, Mapping):
            raise MCPValidationError("MCP result omitted structuredContent")
        plain = {str(key): value for key, value in structured.items()}
        entry = self.spec.schema_manifest[_ALLOWED_TOOL]
        schema = thaw(entry["output_schema"])
        try:
            Draft202012Validator(schema).validate(plain)
        except jsonschema.ValidationError as exc:
            raise MCPValidationError("MCP structuredContent failed its closed schema") from exc
        properties = schema["properties"]
        if set(plain) != set(properties):
            raise MCPValidationError("MCP structuredContent has missing or extra fields")
        for value in plain.values():
            if not isinstance(value, (str, int, bool)) or isinstance(value, float):
                raise MCPValidationError("MCP structuredContent field type is invalid")
            if isinstance(value, str):
                if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
                    raise MCPValidationError("MCP structuredContent contains control characters")
                if len(value.encode("utf-8")) > self.spec.max_output_bytes:
                    raise MCPValidationError("MCP structuredContent exceeds byte limit")
        normalized: dict[str, JsonScalar] = {}
        for key, value in plain.items():
            normalized[key] = value
        if len(canonical_json_bytes(normalized)) > self.spec.max_output_bytes:
            raise MCPValidationError("MCP structuredContent exceeds output byte limit")
        return normalized

    async def _drop_connection(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is not None:
            await connection.close()

    async def _ensure_connection(
        self,
        *,
        deadline_ns: int,
        guard: Callable[[], None],
        clock_ns: Callable[[], int],
    ) -> _MCPConnection:
        connection = self._connection
        if connection is not None and connection.alive and not connection.tool_list_changed:
            return connection
        if connection is not None:
            await self._drop_connection()
        if self._tool_list_changed:
            raise MCPSchemaDriftError("server tool list changed; refusing to reuse schemas")

        def changed() -> None:
            self._tool_list_changed = True

        fresh = _MCPConnection(self.spec, on_tool_list_changed=changed)
        await fresh.start(deadline_ns=deadline_ns, guard=guard, clock_ns=clock_ns)
        self._connection = fresh
        return fresh

    async def _call_once(
        self,
        operation_id: str,
        arguments: Mapping[str, Any],
        *,
        deadline_ns: int,
        startup_deadline_ns: int,
        guard: Callable[[], None],
        clock_ns: Callable[[], int],
    ) -> dict[str, JsonScalar]:
        connection = await self._ensure_connection(
            deadline_ns=startup_deadline_ns,
            guard=guard,
            clock_ns=clock_ns,
        )
        call_now_ns = int(clock_ns())
        if call_now_ns >= deadline_ns:
            raise MCPTimeoutError("MCP read deadline elapsed before call")
        effective_deadline = min(
            deadline_ns,
            call_now_ns + self.spec.timeout_ms * 1_000_000,
        )

        def call_guard() -> None:
            guard()
            if connection.tool_list_changed:
                raise MCPSchemaDriftError("server tool list changed during call")

        try:
            result = await connection.call_tool(
                operation_id,
                arguments,
                deadline_ns=effective_deadline,
                guard=call_guard,
                clock_ns=clock_ns,
            )
        except BaseException:
            await self._drop_connection()
            raise
        if connection.tool_list_changed or self._tool_list_changed:
            await self._drop_connection()
            raise MCPSchemaDriftError("server sent a tool-list-changed notification")
        return self._validate_output(result)

    async def invoke(
        self,
        operation_id: str,
        bindings: Mapping[str, JsonScalar],
        *,
        guard: Callable[[], None] | None = None,
        deadline_ns: int | None = None,
        clock_ns: Callable[[], int] | None = None,
    ) -> dict[str, JsonScalar]:
        """Invoke the single mapped read tool, retrying at most once on timeout."""
        self._verify_sdk()
        self._verify_executable()
        arguments = self._validate_bindings(operation_id, bindings)
        clock = clock_ns if clock_ns is not None else time.monotonic_ns
        now_ns = int(clock())
        final_deadline = (1 << 62) if deadline_ns is None else deadline_ns
        active_guard = guard if guard is not None else (lambda: None)
        async with self._lock:
            attempts = 0
            while True:
                attempts += 1
                self.attempt_count += 1
                now_ns = int(clock())
                if now_ns > final_deadline:
                    await self._drop_connection()
                    raise MCPTimeoutError("MCP read deadline elapsed")
                startup_deadline = min(
                    final_deadline,
                    now_ns + MCP_STARTUP_TIMEOUT_MS * 1_000_000,
                )
                try:
                    output = await self._call_once(
                        operation_id,
                        arguments,
                        deadline_ns=final_deadline,
                        startup_deadline_ns=startup_deadline,
                        guard=active_guard,
                        clock_ns=clock,
                    )
                    return output
                except MCPTimeoutError:
                    await self._drop_connection()
                    if attempts >= 2 or int(clock()) >= final_deadline:
                        raise
                except (StopRequested, asyncio.CancelledError):
                    await self._drop_connection()
                    raise

    async def close(self) -> None:
        async with self._lock:
            await self._drop_connection()
