"""Ticket 12 acceptance tests: trusted Linux CLI, approvals, controls and Mac host.

The suite drives the real operator CLI through a Linux controlling PTY, real
disposable Chromium/Toolkit fixtures, the owner-only local control socket, the
crash-safe journal and recovery, the bundled macOS worker bootstrap over real
anonymous pipes, and static/offline contracts for the signed Swift host.
Provider calls, paid services, real credentials and public network access are
never used; every test isolates private state under a temporary directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import os
import platform
import pty
import queue
import re
import select
import socket
import stat
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from bench.cases import find_case
from bench.fixtures import start

from deskagent.contracts import (
    Check,
    CheckOp,
    Effect,
    ErrorCode,
    FakeClock,
    FakeRegistry,
    Intent,
    Lane,
    Mode,
    Node,
    Observation,
    Proposal,
    Result,
    ResultEffect,
    ResultStatus,
    Scope,
    Slot,
    SlotKind,
    SlotOrigin,
    Step,
    StepOp,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
    resolve_intent,
)
from deskagent.drivers.desktop import APP_BUNDLE_ID
from deskagent.drivers.desktop.macos import (
    MacHostBridge,
    approval_prompt_body,
    build_approval_body,
    canonical_approval_digest,
    mask_approval_display,
)
from deskagent.operator import approval as approval_module
from deskagent.operator import session as operator_session
from deskagent.operator.approval import ApprovalSurfaceError, OperatorApprovalSurface
from deskagent.operator.config import (
    EXIT_BLOCKED,
    EXIT_CANCELLED,
    EXIT_FAILURE,
    EXIT_INVALID,
    EXIT_NEEDS_REVIEW,
    EXIT_VERIFIED,
    PROVIDER_API_KEY_ID,
    OperatorPaths,
    OperatorUsageError,
    ScopeStore,
    escape_terminal_text,
    parse_worker_intent,
    resolve_operator_paths,
    sanitize_json_value,
    stable_account_home,
)
from deskagent.operator.session import (
    HostBridgeKeychain,
    LocalControlClient,
    OperatorControlServer,
    OperatorSession,
)
from deskagent.operator.status import (
    TERMINAL_EXIT_CODES,
    TERMINAL_LABELS,
    TERMINAL_STATES,
    exit_code_for_status,
    inspect_unresolved_receipts,
    purge_scope,
    read_last_status,
    render_report_lines,
    render_status_lines,
    review_run,
    run_doctor,
    status_state_for,
    write_run_artifacts,
)
from deskagent.runtime import RuntimePorts
from deskagent.runtime import run as runtime_run
from deskagent.runtime.verify import expected_check_id
from deskagent.safety import (
    Approval,
    ApprovalError,
    ApprovalPrompt,
    OperationSpec,
    PermitAuthority,
    StopController,
    StopReason,
    Surface,
    TargetSpec,
    WatchdogHealth,
    begin_approval,
    classify,
    clear_local_secrets,
    load_profile,
    register_local_secret,
)
from deskagent.state import (
    ActionState,
    FakeKeychain,
    Journal,
    KeychainError,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "operator_status.json"
STATUS_FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
CLOCK_START = 5_000_000_000

# Captured before the autouse offline test guard swaps socket methods.  The
# owner-only local control-socket tests restore only local AF_UNIX connects;
# no INET/DNS/outbound socket is ever opened by this suite.
_REAL_SOCKET_TYPE = socket.socket
_REAL_SOCKET_CONNECT = socket.socket.connect
_REAL_SOCKET_CONNECT_EX = socket.socket.connect_ex


def _allow_local_unix_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_TYPE)
    monkeypatch.setattr(_REAL_SOCKET_TYPE, "connect", _REAL_SOCKET_CONNECT)
    monkeypatch.setattr(_REAL_SOCKET_TYPE, "connect_ex", _REAL_SOCKET_CONNECT_EX)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _base_env(
    *,
    state_root: Path | None = None,
    home: Path | None = None,
    path: str | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("ANTHROPIC") or key.startswith("DESKAGENT_"):
            env.pop(key, None)
    env["PYTHONPATH"] = str(SRC_DIR)
    if not env.get("PLAYWRIGHT_BROWSERS_PATH"):
        cache_base = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
        candidate = cache_base / "ms-playwright"
        if candidate.is_dir():
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(candidate)
    if home is not None:
        env["HOME"] = str(home)
        env["TMPDIR"] = str(home)
    if path is not None:
        env["PATH"] = path
    if state_root is not None:
        env["DESKAGENT_STATE_ROOT"] = str(state_root)
    if extra:
        env.update(extra)
    return env


def _cli_env(
    state_root: Path,
    *,
    home: Path | None = None,
    path: str | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    return _base_env(state_root=state_root, home=home, path=path, extra=extra)


def _run_cli(
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    input_text: str = "",
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    cwd = env.get("TMPDIR")
    workdir = cwd if cwd is not None and Path(cwd).is_dir() else str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "deskagent.cli", *args],
        cwd=workdir,
        env=dict(env),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _parse_json_stdout(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    assert lines, (result.returncode, result.stdout, result.stderr)
    payload = json.loads(lines[-1])
    assert isinstance(payload, dict)
    return cast(dict[str, Any], payload)


@dataclass(frozen=True)
class PtyCliResult:
    exit_code: int
    stdout: bytes
    stderr: bytes


def _run_cli_pty(
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    interactions: Sequence[tuple[bytes, bytes]],
    timeout: float = 40.0,
    redirect_stderr: Path | None = None,
) -> PtyCliResult:
    """Run the CLI with stdin on a controlling PTY and stdout on a pipe.

    By default stderr is the PTY too (as in a normal terminal).  Passing
    ``redirect_stderr`` redirects only fd 2 to a regular file while stdin and
    /dev/tty remain the controlling foreground terminal, proving trusted
    prompts/previews still go to the TTY and never to redirected stderr.
    """
    stdout_r, stdout_w = os.pipe()
    pid, master = pty.fork()
    if pid == 0:  # pragma: no cover - child process
        with contextlib.suppress(OSError):
            os.close(stdout_r)
            os.dup2(stdout_w, 1)
            os.close(stdout_w)
            if redirect_stderr is not None:
                err_fd = os.open(
                    redirect_stderr,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    0o600,
                )
                os.dup2(err_fd, 2)
                if err_fd != 2:
                    os.close(err_fd)
        os.execvpe(
            sys.executable,
            [sys.executable, "-m", "deskagent.cli", *args],
            dict(env),
        )
    os.close(stdout_w)
    os.set_blocking(stdout_r, False)
    os.set_blocking(master, False)
    stdout = bytearray()
    stderr = bytearray()
    pending = list(interactions)
    status: int | None = None
    deadline = time.monotonic() + timeout
    stdout_eof = False
    stderr_eof = False
    try:
        while True:
            if status is None:
                done, raw_status = os.waitpid(pid, os.WNOHANG)
                if done:
                    status = os.waitstatus_to_exitcode(raw_status)
            fds: list[int] = []
            if not stdout_eof:
                fds.append(stdout_r)
            if not stderr_eof:
                fds.append(master)
            if fds:
                ready, _, _ = select.select(fds, [], [], 0.02)
                for fd in ready:
                    try:
                        chunk = os.read(fd, 8192)
                    except (BlockingIOError, OSError):
                        chunk = b""
                    if fd == stdout_r:
                        if chunk:
                            stdout.extend(chunk)
                        else:
                            stdout_eof = True
                    else:
                        if chunk:
                            stderr.extend(chunk)
                        else:
                            stderr_eof = True
            if pending and pending[0][0] in bytes(stderr):
                _prompt, response = pending.pop(0)
                os.write(master, response)
            if status is not None and stdout_eof and stderr_eof:
                break
            if time.monotonic() > deadline:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, 9)
                _, raw_status = os.waitpid(pid, 0)
                status = os.waitstatus_to_exitcode(raw_status)
                raise AssertionError(
                    "PTY CLI timed out; "
                    f"stdout={bytes(stdout)!r} stderr={bytes(stderr)!r} pending={pending!r}"
                )
            if status is not None and not fds:
                break
    finally:
        with contextlib.suppress(OSError):
            os.close(stdout_r)
        with contextlib.suppress(OSError):
            os.close(master)
        if status is None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, 9)
            with contextlib.suppress(ChildProcessError):
                os.waitpid(pid, 0)
    assert status is not None
    return PtyCliResult(exit_code=status, stdout=bytes(stdout), stderr=bytes(stderr))


def _pty_cli_payload(result: PtyCliResult) -> dict[str, Any]:
    lines = [line for line in result.stdout.decode("utf-8").splitlines() if line.strip()]
    assert lines, (result.exit_code, result.stdout, result.stderr)
    payload = json.loads(lines[-1])
    assert isinstance(payload, dict)
    return cast(dict[str, Any], payload)


class _PtyTerminal:
    """In-process PTY pair for driving the approval surface without a child."""

    def __init__(self) -> None:
        self.master, self.slave = os.openpty()
        os.set_blocking(self.master, False)

    def read(self) -> bytes:
        chunks: list[bytes] = []
        while True:
            try:
                chunk = os.read(self.master, 65536)
            except (BlockingIOError, OSError):
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)

    async def read_until(self, needle: bytes, *, timeout: float = 3.0) -> bytes:
        buffer = bytearray()
        deadline = time.monotonic() + timeout
        while needle not in buffer:
            chunk = self.read()
            if chunk:
                buffer.extend(chunk)
                continue
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"PTY prompt timeout waiting for {needle!r}; got {bytes(buffer)!r}"
                )
            await asyncio.sleep(0.001)
        return bytes(buffer)

    async def drain(self) -> bytes:
        await asyncio.sleep(0.01)
        return self.read()

    def write(self, data: bytes) -> None:
        os.write(self.master, data)

    def close(self) -> None:
        for fd in (self.master, self.slave):
            with contextlib.suppress(OSError):
                os.close(fd)


def _make_commit_fixture(
    *,
    recipient_value: str = "evil\x1b[31m\u202e@example.test",
    target_display: str = "Send \u202e payment",
) -> tuple[Scope, Task, StopController, PermitAuthority, Intent, Any]:
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="tenant-test",
        roots=[],
        origins=["https://example.com"],
        windows=[],
        policy_rev=1,
    )
    task = Task(
        v=1,
        id=new_uuid4(),
        profile="base",
        goal="ticket 12 approval test",
        scope_id=scope.id,
        slots={
            "value": Slot(kind=SlotKind.TEXT, value="hello", origin=SlotOrigin.USER),
            "recipient": Slot(kind=SlotKind.TEXT, value=recipient_value, origin=SlotOrigin.USER),
        },
        checks=[
            Check(
                reader="reader1",
                subject="subject:1",
                field="value",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=["click", "fill", "inspect"],
        deadline_ms=30_000,
    )
    controller = StopController()
    authority = PermitAuthority(controller)
    intent = Intent(
        run_id=new_uuid4(),
        action_id=new_uuid4(),
        epoch=controller.epoch,
        lane=Lane.BROWSER,
        op=StepOp.CLICK,
        target="n2",
        bindings={"recipient": recipient_value},
        scope_id=scope.id,
        revision=1,
        before=[],
        after=[],
        effect=Effect.COMMIT,
        deadline_ns=controller.now_ns() + 30_000_000_000,
    )
    surface = Surface(
        scope=scope,
        account=scope.account,
        lane=Lane.BROWSER,
        surface="page",
        origin="https://example.com",
        domain="example.com",
        targets={
            "n2": TargetSpec(
                ref="n2",
                role="button",
                label="Send",
                display_target=target_display,
                visible=True,
                enabled=True,
            )
        },
        operations={
            "n2": OperationSpec(id="browser.click", effect=Effect.COMMIT, known_effect=True)
        },
        profile=load_profile(),
        controller=controller,
        authority=authority,
        watchdog=WatchdogHealth.managed_ready(),
        attended=True,
        unattended=False,
        resource_version=1,
    )
    decision = classify(intent, task, surface)
    assert decision.allowed is True, decision.reasons
    assert decision.requires_approval is True
    return scope, task, controller, authority, intent, decision


def _fresh_commit_decision(
    scope: Scope,
    task: Task,
    controller: StopController,
    authority: PermitAuthority,
    *,
    recipient_value: str = "evil\x1b[31m\u202e@example.test",
) -> tuple[Intent, Any]:
    intent = Intent(
        run_id=new_uuid4(),
        action_id=new_uuid4(),
        epoch=controller.epoch,
        lane=Lane.BROWSER,
        op=StepOp.CLICK,
        target="n2",
        bindings={"recipient": recipient_value},
        scope_id=scope.id,
        revision=1,
        before=[],
        after=[],
        effect=Effect.COMMIT,
        deadline_ns=controller.now_ns() + 30_000_000_000,
    )
    surface = Surface(
        scope=scope,
        account=scope.account,
        lane=Lane.BROWSER,
        surface="page",
        origin="https://example.com",
        domain="example.com",
        targets={
            "n2": TargetSpec(
                ref="n2",
                role="button",
                label="Send",
                display_target="Send payment",
                visible=True,
                enabled=True,
            )
        },
        operations={
            "n2": OperationSpec(id="browser.click", effect=Effect.COMMIT, known_effect=True)
        },
        profile=load_profile(),
        controller=controller,
        authority=authority,
        watchdog=WatchdogHealth.managed_ready(),
        attended=True,
        unattended=False,
        resource_version=1,
    )
    decision = classify(intent, task, surface)
    assert decision.allowed is True, decision.reasons
    return intent, decision


class _CapturePrompts:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.prompts: list[ApprovalPrompt] = []
        original = begin_approval

        def wrapper(
            intent: Intent,
            *,
            decision: Any = None,
            authority: PermitAuthority | None = None,
        ) -> ApprovalPrompt:
            prompt = original(intent, decision=decision, authority=authority)
            self.prompts.append(prompt)
            return prompt

        monkeypatch.setattr(approval_module, "begin_approval", wrapper)


async def _wait_approval_prompt(terminal: _PtyTerminal) -> tuple[bytes, str]:
    buffer = bytearray()
    deadline = time.monotonic() + 3.0
    while True:
        chunk = terminal.read()
        if chunk:
            buffer.extend(chunk)
        if b"Type exactly: approve " in buffer and b"> " in buffer:
            match = re.search(rb"Type exactly: approve ([0-9A-F]{6})", bytes(buffer))
            assert match is not None, bytes(buffer)
            return bytes(buffer), match.group(1).decode("ascii")
        if time.monotonic() > deadline:
            raise AssertionError(f"approval prompt was not displayed: {bytes(buffer)!r}")
        await asyncio.sleep(0.001)


def _blocked_socket(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("network socket must not be opened")


def _blocked_connect(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("network connection must not be opened")


def _blocked_network_socket(
    family: int = socket.AF_INET,
    type: int = socket.SOCK_STREAM,
    proto: int = 0,
    fileno: int | None = None,
) -> socket.socket:
    if family == socket.AF_UNIX:
        return _REAL_SOCKET_TYPE(family, type, proto, fileno)
    raise AssertionError("network socket must not be opened")


def _controller_stopped(controller: StopController) -> bool:
    return bool(controller.stopped)


class _SlowPlanner:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = 0

    async def decide(self, context: Any, deadline: int) -> Proposal:
        del context, deadline
        self.calls += 1
        self.started.set()
        while not self.release.is_set():
            await asyncio.sleep(0.005)
        return Proposal(
            v=1,
            observation="unused",
            mode=Mode.FINISH,
            message=None,
            steps=[],
        )


class _SkillProposalPlanner:
    def __init__(self, skill_name: str) -> None:
        self.skill_name = skill_name
        self.calls = 0
        self.contexts: list[Any] = []

    async def decide(self, context: Any, deadline: int) -> Proposal:
        del deadline
        self.calls += 1
        self.contexts.append(context)
        return Proposal(
            v=1,
            observation=context.observation.id,
            mode=Mode.SKILL,
            message=None,
            steps=[
                Step(
                    op=StepOp.RUN_SKILL,
                    target=self.skill_name,
                    args=[],
                    x=None,
                    y=None,
                )
            ],
        )


class _CommitRuntimeDriver:
    """Minimal concrete driver for a commit approval runtime flow."""

    def __init__(
        self,
        scope: Scope,
        clock: FakeClock,
        controller: StopController,
        authority: PermitAuthority,
        registry: FakeRegistry,
    ) -> None:
        self.scope = scope
        self.clock = clock
        self.controller = controller
        self.authority = authority
        self.registry = registry
        self.run_id = new_uuid4()
        self.closed = False
        self.observe_count = 0
        self.dispatch_count = 0
        self.read_count = 0

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del deadline
        assert scope.id == self.scope.id
        self.observe_count += 1
        return Observation(
            v=1,
            id=f"obs{self.observe_count}",
            run_id=self.run_id,
            lane=Lane.BROWSER,
            scope_id=scope.id,
            surface="page",
            revision=self.observe_count,
            observed_ns=self.clock.now_ns(),
            nodes=[
                Node(
                    ref="n1",
                    role="textbox",
                    label="Field",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["fill", "inspect"],
                ),
                Node(
                    ref="n2",
                    role="button",
                    label="Send",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click", "inspect"],
                ),
            ],
            facts={"title": "Demo"},
            frame_id=None,
        )

    async def resolve(self, step: Step, observation: Observation, task: Task) -> Intent:
        return resolve_intent(
            step,
            observation,
            task,
            registry=self.registry,
            epoch=self.controller.epoch,
            action_id=new_uuid4(),
            deadline_ns=self.clock.now_ns() + task.deadline_ms * 1_000_000,
            effect=Effect.COMMIT,
        )

    async def dispatch(self, intent: Intent, permit: object) -> Result:
        del permit
        self.dispatch_count += 1
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref=None,
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        self.read_count += 1
        if self.read_count == 1:
            return Verdict(
                state=VerdictState.FAIL,
                check_id=expected_check_id(check),
                evidence_ref="ev:fail",
                observed_ns=self.clock.now_ns(),
            )
        return Verdict(
            state=VerdictState.PASS,
            check_id=expected_check_id(check),
            evidence_ref="ev:pass",
            observed_ns=self.clock.now_ns(),
        )

    def policy_surface(
        self,
        observation: Observation,
        scope: Scope,
        intent: Intent,
        task: Task,
    ) -> Surface:
        del intent, task
        return Surface(
            scope=scope,
            account=scope.account,
            lane=Lane.BROWSER,
            surface="page",
            origin="https://example.com",
            domain="example.com",
            targets={
                "n2": TargetSpec(
                    ref="n2",
                    role="button",
                    label="Send",
                    display_target="Send order",
                    visible=True,
                    enabled=True,
                )
            },
            operations={
                "n2": OperationSpec(id="browser.click", effect=Effect.COMMIT, known_effect=True)
            },
            profile=load_profile(),
            controller=self.controller,
            authority=self.authority,
            watchdog=WatchdogHealth.managed_ready(),
            attended=True,
            unattended=False,
            resource_version=observation.revision,
            recipient="ops@example.test",
        )

    async def close(self) -> None:
        self.closed = True


async def _no_sleep(_seconds: float) -> None:
    return None


def _runtime_commit_ports(
    tmp_path: Path,
    *,
    name: str,
    approval_provider: Callable[[Intent, Any], Any] | None,
) -> tuple[RuntimePorts, Task, _CommitRuntimeDriver, Journal, StopController, PermitAuthority]:
    clock = FakeClock(CLOCK_START)
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="tenant-test",
        roots=[],
        origins=["https://example.com"],
        windows=[],
        policy_rev=1,
    )
    task = Task(
        v=1,
        id=new_uuid4(),
        profile="base",
        goal="ticket 12 runtime approval",
        scope_id=scope.id,
        slots={"value": Slot(kind=SlotKind.TEXT, value="hello", origin=SlotOrigin.USER)},
        checks=[
            Check(
                reader="reader1",
                subject="subject:1",
                field="value",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=["click", "fill", "inspect"],
        deadline_ms=30_000,
    )
    registry = FakeRegistry()
    registry.register_reader("reader1", fields=("value",))
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    driver = _CommitRuntimeDriver(scope, clock, controller, authority, registry)
    journal = Journal(
        data_dir=tmp_path / name,
        keychain=FakeKeychain(),
        allowed_roots=(),
        privacy_hardening=False,
    )
    step = Step(op=StepOp.CLICK, target="n2", args=[], x=None, y=None)
    ports = RuntimePorts(
        scope=scope,
        driver=driver,
        registry=registry,
        journal=journal,
        clock=clock,
        controller=controller,
        authority=authority,
        direct_step=step,
        approval_provider=approval_provider,
        lease_path=tmp_path / f"{name}.lock",
        sleep=_no_sleep,
        approval_timeout_ns=5_000_000_000,
    )
    return ports, task, driver, journal, controller, authority


def _terminal_settings(fd: int) -> list[Any]:
    """Terminal attributes without PENDIN, a status bit the macOS kernel sets itself."""
    settings = termios.tcgetattr(fd)
    if sys.platform == "darwin":
        settings[3] &= ~0x20000000
    return settings


# The macOS CLI refuses everything except status and stop; the refusal itself is
# covered by the macos_cli_restricted test below.
linux_cli = pytest.mark.skipif(
    sys.platform == "darwin", reason="the macOS CLI only allows status and stop"
)


# ---------------------------------------------------------------------------
# 1. Command surface, invalid invocation and shared exit-code fixture
# ---------------------------------------------------------------------------


@linux_cli
def test_doctor_json_offline_reports_lanes_and_remediation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    os.chmod(workspace, 0o700)
    env = _cli_env(state, home=tmp_path / "home", path="/usr/bin:/bin")
    result = _run_cli(["doctor", "--json", "--workspace", str(workspace)], env=env)
    payload = _parse_json_stdout(result)
    assert payload["v"] == 1
    assert payload["live"] is False
    assert payload["exit_code"] == result.returncode
    assert set(payload["lanes"]) == {"browser", "workspace", "desktop"}
    assert payload["lanes"]["workspace"]["status"] == "ready"
    assert payload["lanes"]["workspace"]["remediation"] is None
    assert payload["lanes"]["desktop"]["status"] == "unavailable"
    assert payload["lanes"]["desktop"]["remediation"]
    assert "DISPLAY" in payload["lanes"]["desktop"]["detail"]
    assert payload["lanes"]["browser"]["status"] in {"ready", "unavailable"}
    browser_lane = payload["lanes"]["browser"]
    assert browser_lane["checks"]["sandbox_launch"] is None
    assert "configuration_only" in browser_lane["evidence"]
    browser_text = json.dumps(browser_lane, ensure_ascii=False).lower()
    assert "sandbox enabled" not in browser_text
    assert "launched with" not in browser_text
    assert "build-tools" not in json.dumps(payload, ensure_ascii=False)
    if payload["lanes"]["browser"]["status"] == "unavailable":
        assert payload["lanes"]["browser"]["remediation"]
        assert result.returncode == EXIT_BLOCKED
    else:
        assert result.returncode == EXIT_VERIFIED
    assert payload["status"] in {"ready", "blocked"}
    assert payload["provider"]["status"] == "unavailable"
    assert payload["watchdog"]["status"] == "unavailable"
    for name in (
        "runtime",
        "os_target",
        "sdk",
        "policy_profiles",
        "storage_permissions",
        "journal",
    ):
        assert payload["checks"][name]["status"] == "ready"
    assert payload["unresolved_receipts"] == []
    assert stat.S_IMODE(state.stat().st_mode) == 0o700

    # The offline doctor never opens a network socket in-process either.
    monkeypatch.setattr(socket, "socket", _blocked_socket)
    monkeypatch.setattr(socket, "create_connection", _blocked_connect)
    paths = resolve_operator_paths(state)
    report = run_doctor(paths, workspace=str(workspace), live=False)
    assert report.payload["live"] is False
    assert report.payload["lanes"]["desktop"]["status"] == "unavailable"
    assert report.exit_code in {EXIT_VERIFIED, EXIT_BLOCKED}


def test_orders_origin_is_strictly_reviewed_127_0_0_1_port(tmp_path: Path) -> None:
    paths = resolve_operator_paths(tmp_path / "state")
    accepted = OperatorSession(
        paths,
        profile_name="orders",
        origin="http://127.0.0.1:8123",
        mode="tty",
        require_foreground_tty=False,
    )
    assert accepted.origin == "http://127.0.0.1:8123"
    assert accepted.origin_host == "127.0.0.1"
    for bad in (
        None,
        "",
        "http://localhost:8123",
        "http://[::1]:8123",
        "https://127.0.0.1:8123",
        "http://127.0.0.1",
        "http://127.0.0.1:8123/path",
        "http://127.0.0.1:8123/?x=1",
        "http://127.0.0.1:8123/#frag",
        "http://user@127.0.0.1:8123",
        "http://127.0.0.2:8123",
    ):
        with pytest.raises(OperatorUsageError):
            OperatorSession(
                paths,
                profile_name="orders",
                origin=bad,
                mode="tty",
                require_foreground_tty=False,
            )


def test_status_idle_and_stop_without_run(tmp_path: Path) -> None:
    state = tmp_path / "state"
    env = _cli_env(state, home=tmp_path / "home", path="/usr/bin:/bin")

    idle = _run_cli(["status", "--json"], env=env)
    idle_payload = _parse_json_stdout(idle)
    assert idle.returncode == 0
    assert idle_payload["v"] == 1 and idle_payload["ok"] is True
    assert idle_payload["active"] is False
    assert idle_payload["state"] == "idle"
    assert idle_payload["status"] == "IDLE"
    assert idle_payload["exit_code"] == 0
    assert idle_payload["reason"] == "no_active_run"
    assert not state.exists()

    stop = _run_cli(["stop", "--json"], env=env)
    stop_payload = _parse_json_stdout(stop)
    assert stop.returncode == EXIT_BLOCKED
    assert stop_payload["ok"] is False
    assert stop_payload["status"] == "BLOCKED"
    assert stop_payload["error"] == "no_active_run"
    assert stop_payload["exit_code"] == EXIT_BLOCKED
    assert "operator task" in str(stop_payload["remediation"])
    assert "retry status/stop" in str(stop_payload["remediation"])


@linux_cli
def test_invalid_invocations_are_rejected(tmp_path: Path) -> None:
    env = _cli_env(tmp_path / "state", home=tmp_path / "home", path="/usr/bin:/bin")
    for argv in (
        ["run", "--profile", "/etc/passwd", "--json"],
        ["run", "--profile", "unknown", "--json"],
        ["run", "--profile", "workspace", "--goal", "secret", "--json"],
        ["run", "--profile", "workspace", "--body", "secret", "--json"],
        ["skill", "run", "unknown.skill", "--json"],
        ["review", "--json"],
        ["review", "../escape", "--json"],
        ["purge", "--json"],
        ["purge", "--scope", "../escape", "--json"],
        ["not-a-command", "--json"],
    ):
        result = _run_cli(argv, env=env)
        payload = _parse_json_stdout(result)
        assert result.returncode == EXIT_INVALID, (argv, result.stdout, result.stderr)
        assert payload["v"] == 1
        assert payload["ok"] is False
        assert payload["error"] == "invalid_invocation"
        assert payload["exit_code"] == EXIT_INVALID
        assert payload["status"] == "FAILED"
        assert payload["reason"]

    missing = _run_cli(["review", new_uuid4(), "--json"], env=env)
    missing_payload = _parse_json_stdout(missing)
    assert missing.returncode == EXIT_FAILURE
    assert missing_payload["error"] == "run_not_found"
    assert missing_payload["exit_code"] == EXIT_FAILURE

    purge_clean = _run_cli(["purge", "--scope", new_uuid4(), "--json"], env=env)
    purge_payload = _parse_json_stdout(purge_clean)
    assert purge_clean.returncode == EXIT_VERIFIED
    assert purge_payload["ok"] is True
    assert purge_payload["receipts_deleted"] == 0
    assert purge_payload["unresolved_preserved"] == 0

    relative = _run_cli(
        ["skill", "run", "workspace.create_draft", "--workspace", "relative/ws", "--json"],
        env=env,
    )
    relative_payload = _parse_json_stdout(relative)
    assert relative.returncode == EXIT_INVALID
    assert "absolute" in relative_payload["reason"]


def test_macos_cli_allows_only_status_and_stop_before_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import deskagent.cli as cli_module

    called: list[str] = []

    def forbidden(label: str) -> Callable[..., Any]:
        def _raise(*_args: Any, **_kwargs: Any) -> Any:
            called.append(label)
            raise AssertionError(f"{label} must not run on macOS CLI rejection")

        return _raise

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli_module, "resolve_operator_paths", forbidden("paths"))
    monkeypatch.setattr(cli_module, "run_doctor", forbidden("doctor"))
    monkeypatch.setattr(cli_module, "review_run", forbidden("review"))
    monkeypatch.setattr(cli_module, "purge_scope", forbidden("purge"))
    monkeypatch.setattr(cli_module, "_collect_run_inputs", forbidden("prompts"))
    monkeypatch.setattr(cli_module, "OperatorSession", forbidden("session"))
    for command in (
        ["doctor", "--json"],
        ["run", "--profile", "orders", "--json"],
        ["skill", "run", "workspace.create_draft", "--json"],
        ["review", "run-1", "--json"],
        ["purge", "--scope", "scope-1", "--json"],
    ):
        capsys.readouterr()
        code = cli_module.main(command)
        captured = capsys.readouterr()
        payload = json.loads(captured.out.strip().splitlines()[-1])
        assert code == EXIT_BLOCKED, (command, payload)
        assert payload["error"] == "macos_cli_restricted"
        assert payload["status"] == "BLOCKED"
        assert "DeskAgent.app" in payload["remediation"]
        assert "status" in payload["remediation"] and "stop" in payload["remediation"]
        assert captured.err == ""
    assert called == []

    # Patching only platform.system also activates the macOS restriction.
    monkeypatch.setattr(sys, "platform", "linux")
    capsys.readouterr()
    assert cli_module.main(["doctor", "--json"]) == EXIT_BLOCKED
    only_platform = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert only_platform["error"] == "macos_cli_restricted"
    assert called == []

    # status and stop remain allowed on macOS and reach their handlers only.
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        cli_module,
        "resolve_operator_paths",
        lambda *_args, **_kwargs: resolve_operator_paths(tmp_path / "state"),
    )

    class _AllowedControlClient:
        def __init__(self, _paths: OperatorPaths) -> None:
            pass

        def request(self, command: str) -> dict[str, Any]:
            if command == "status":
                return {
                    "v": 1,
                    "ok": True,
                    "command": "status",
                    "status": {
                        "state": "running",
                        "status": "RUNNING",
                        "profile": "workspace",
                        "run_id": "run-active",
                        "epoch": 1,
                        "pid": 123,
                        "active": True,
                        "stopped": False,
                    },
                }
            return {
                "v": 1,
                "ok": True,
                "command": "stop",
                "stopped": True,
                "reason": "stop_command",
                "epoch": 2,
                "fence_ns": 99,
            }

    monkeypatch.setattr(cli_module, "LocalControlClient", _AllowedControlClient)
    capsys.readouterr()
    assert cli_module.main(["status", "--json"]) == 0
    status_payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert status_payload["active"] is True and status_payload["ok"] is True
    assert cli_module.main(["stop", "--json"]) == 0
    stop_payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert stop_payload["stopped"] is True and stop_payload["exit_code"] == 0
    assert called == []


def test_exit_code_mapping_matches_shared_fixture() -> None:
    assert STATUS_FIXTURE["exit_codes"] == TERMINAL_EXIT_CODES
    assert STATUS_FIXTURE["labels"] == TERMINAL_LABELS
    assert list(TERMINAL_STATES) == STATUS_FIXTURE["states"]
    assert STATUS_FIXTURE["platform_exit_codes"]["invalid_invocation"] == EXIT_INVALID
    for status, code in STATUS_FIXTURE["exit_codes"].items():
        assert exit_code_for_status(status) == code
    for case in STATUS_FIXTURE["cases"]:
        assert exit_code_for_status(case["status"]) == case["exit_code"]
        assert status_state_for(case["status"]) == case["state"]


# ---------------------------------------------------------------------------
# 2. Trusted PTY input, real Toolkit workspace drafts, modes and scope IDs
# ---------------------------------------------------------------------------


@linux_cli
def test_workspace_skill_cli_pty_verifies_draft_modes_and_scope_persistence(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    env = _cli_env(state, home=home, path="/nonexistent")
    goal = "UNIQUE-GOAL-7f31c2"
    dest = "drafts/cli-note.txt"
    body = "UNIQUE-BODY-9b42e8"
    interactions = [
        (b"Goal (input hidden", f"{goal}\n".encode()),
        (b"Enter draft path below drafts/", f"{dest}\n".encode()),
        (b"Enter draft body text", f"{body}\n".encode()),
        (b"Type 'run' to start", b"run\n"),
    ]
    result = _run_cli_pty(
        [
            "skill",
            "run",
            "workspace.create_draft",
            "--workspace",
            str(workspace),
            "--account",
            "acct-test",
            "--json",
        ],
        env=env,
        interactions=interactions,
    )
    assert result.exit_code == EXIT_VERIFIED, (result.stdout, result.stderr)
    payload = _pty_cli_payload(result)
    assert payload["v"] == 1
    assert payload["ok"] is True
    assert payload["status"] == "VERIFIED"
    assert payload["state"] == "verified"
    assert payload["label"] == "verified"
    assert payload["exit_code"] == EXIT_VERIFIED
    assert payload["reason"] == "task_verified"
    assert payload["skill"] == "workspace.create_draft"
    assert payload["profile"] == "workspace"
    assert payload["planner_calls"] == 0
    assert payload["provider_requests"] == 0
    assert payload["dispatches"] == 1
    assert payload["estimated_cost_micro_usd"] == 0
    assert payload["confirmed_cost_micro_usd"] == 0
    assert payload["outstanding_actions"] == []
    verdicts = payload["verdicts"]
    assert [(item["check_id"], item["state"]) for item in verdicts] == [
        ("workspace_reader.content", "pass"),
        ("workspace_reader.exists", "pass"),
    ]
    assert all(item["evidence_ref"] for item in verdicts)
    assert payload["receipts"] and payload["receipts"][0]["state"] == "VERIFIED"
    scope_id = payload["scope_id"]
    run_id = payload["run_id"]
    assert re.fullmatch(r"[0-9a-f-]{36}", scope_id)
    assert re.fullmatch(r"[0-9a-f-]{36}", run_id)

    draft = workspace / dest
    assert draft.read_bytes() == body.encode("utf-8")
    assert stat.S_IMODE(workspace.stat().st_mode) == 0o700
    assert stat.S_IMODE((workspace / "drafts").stat().st_mode) == 0o700
    assert stat.S_IMODE(draft.stat().st_mode) == 0o600

    # Hidden trusted inputs were not echoed or persisted in reports/state.
    stderr = result.stderr.decode("utf-8", "replace")
    assert goal not in stderr
    assert dest not in stderr
    assert body not in stderr
    assert goal not in result.stdout.decode("utf-8")
    assert body not in result.stdout.decode("utf-8")
    assert dest not in result.stdout.decode("utf-8")
    state_files = [path for path in state.rglob("*") if path.is_file()]
    assert state_files
    for path in state_files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
        data = path.read_bytes()
        for secret in (goal.encode(), dest.encode(), body.encode()):
            assert secret not in data, path
    for path in [state, *[p for p in state.rglob("*") if p.is_dir()]]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700, path
    assert stat.S_IMODE((state / "scopes.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((state / "run" / "status.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((state / "run" / "last-run.json").stat().st_mode) == 0o600

    # A second fresh process with the same scope definition reuses the scope ID.
    second_dest = "drafts/cli-note-2.txt"
    second_body = "Second verified body"
    second = _run_cli_pty(
        [
            "skill",
            "run",
            "workspace.create_draft",
            "--workspace",
            str(workspace),
            "--account",
            "acct-test",
            "--json",
        ],
        env=env,
        interactions=[
            (b"Goal (input hidden", b"Second draft\n"),
            (b"Enter draft path below drafts/", f"{second_dest}\n".encode()),
            (b"Enter draft body text", f"{second_body}\n".encode()),
            (b"Type 'run' to start", b"run\n"),
        ],
    )
    assert second.exit_code == EXIT_VERIFIED, (second.stdout, second.stderr)
    second_payload = _pty_cli_payload(second)
    assert second_payload["scope_id"] == scope_id
    assert second_payload["run_id"] != run_id
    assert (workspace / second_dest).read_bytes() == second_body.encode("utf-8")
    scopes = json.loads((state / "scopes.json").read_text(encoding="utf-8"))
    assert list(scopes["scopes"].values()) == [scope_id]


@linux_cli
def test_cli_final_confirmation_flushes_queued_typeahead(tmp_path: Path) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    env = _cli_env(state, home=tmp_path / "home", path="/nonexistent")
    result = _run_cli_pty(
        [
            "skill",
            "run",
            "workspace.create_draft",
            "--workspace",
            str(workspace),
            "--account",
            "queue-test",
            "--json",
        ],
        env=env,
        interactions=[
            (b"Goal (input hidden", b"Flush queued typeahead\n"),
            (b"Enter draft path below drafts/", b"drafts/queued.txt\n"),
            # The stale second line is queued before the final confirmation
            # prompt is displayed; tcflush must discard it.
            (b"Enter draft body text", b"queued body\nstale-cancel\n"),
            (b"Type 'run' to start", b"run\n"),
        ],
    )
    assert result.exit_code == EXIT_VERIFIED, (result.stdout, result.stderr)
    payload = _pty_cli_payload(result)
    assert payload["status"] == "VERIFIED"
    assert (workspace / "drafts" / "queued.txt").read_text(encoding="utf-8") == "queued body"
    assert "stale-cancel" not in result.stderr.decode("utf-8", "replace")


@linux_cli
def test_cli_pre_dispatch_egress_preview_uses_trusted_tty_and_escapes_fields(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    weird_workspace = tmp_path / "workspace-\u202e-escape"
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    env = _cli_env(state, home=home, path="/nonexistent")
    redirect = tmp_path / "redirected-stderr-local.txt"
    goal = "PREVIEW-SECRET-GOAL-4c1"
    dest = "drafts/preview-secret.txt"
    body = "PREVIEW-SECRET-BODY-8a2"
    account = "acct-\u202e-safe"
    result = _run_cli_pty(
        [
            "skill",
            "run",
            "workspace.create_draft",
            "--workspace",
            str(weird_workspace),
            "--account",
            account,
            "--json",
        ],
        env=env,
        redirect_stderr=redirect,
        interactions=[
            (b"Goal (input hidden", f"{goal}\n".encode()),
            (b"Enter draft path below drafts/", f"{dest}\n".encode()),
            (b"Enter draft body text", f"{body}\n".encode()),
            (b"Type 'run' to start", b"run\n"),
        ],
    )
    assert result.exit_code == EXIT_VERIFIED, (result.stdout, result.stderr)
    payload = _pty_cli_payload(result)
    assert payload["status"] == "VERIFIED"
    assert (weird_workspace / dest).read_bytes() == body.encode("utf-8")
    trusted = result.stderr.decode("utf-8", "replace")
    redirected = redirect.read_text(encoding="utf-8")

    # Redirected stderr never receives prompts, summary or preview data.
    assert "Goal (input hidden" in trusted
    assert "Goal (input hidden" not in redirected
    for marker in (
        "Account: acct-\\u202e-safe",
        "Workspace root: ",
        "workspace-\\u202e-escape",
        "Allowed operations: workspace.create_draft, workspace.read_text",
        "Expected verified outcome:",
        "Execution path: trusted local reviewed skill workspace.create_draft",
        "Cloud egress: NONE — local-only execution. Orders searches use loopback HTTP.",
        "Data leaving the device to cloud: none.",
        "Slot fields/content used locally only (values hidden; never sent off device):",
        "dest [text, origin=user]",
        "body [text, origin=trusted_read]",
        "Goal: used locally only (value hidden).",
        "Sensitive goal and slot values are hidden and not displayed.",
    ):
        assert marker in trusted, (marker, trusted)
    assert "\u202e" not in trusted
    for secret in (goal, dest, body):
        assert secret not in trusted, secret
    for forbidden in (
        "Cloud egress:",
        "Account:",
        "Allowed operations:",
        "Slot fields/content",
        "Workspace root:",
    ):
        assert forbidden not in redirected, forbidden
    for secret in (goal, dest, body, account, str(weird_workspace)):
        assert secret not in redirected, secret

    # Natural-language planner preview explicitly discloses named cloud egress
    # and every slot field/content that may leave, still before confirmation.
    redirect_natural = tmp_path / "redirected-stderr-natural.txt"
    natural_goal = "NATURAL-PREVIEW-SECRET-9d1"
    natural_query = "NATURAL-QUERY-SECRET-5e7"
    natural = _run_cli_pty(
        [
            "run",
            "--profile",
            "orders",
            "--origin",
            "http://127.0.0.1:8123",
            "--json",
        ],
        env=env,
        redirect_stderr=redirect_natural,
        interactions=[
            (b"Goal (input hidden", f"{natural_goal}\n".encode()),
            (b"Enter order query", f"{natural_query}\n".encode()),
            (b"Type 'run' to start", b"run\n"),
        ],
    )
    assert natural.exit_code == EXIT_BLOCKED, (natural.stdout, natural.stderr)
    natural_payload = _pty_cli_payload(natural)
    assert natural_payload["status"] == "BLOCKED"
    assert natural_payload["reason"] == "provider_credentials_unavailable"
    natural_trusted = natural.stderr.decode("utf-8", "replace")
    natural_redirected = redirect_natural.read_text(encoding="utf-8")
    for marker in (
        "Account: operator-local",
        "Loopback origin: http://127.0.0.1:8123",
        "Allowed operations: orders.search, orders.select",
        "Expected verified outcome:",
        "Execution path: natural-language planner — named cloud provider: Anthropic Claude Haiku 5.5 (model claude-haiku-5-5) via the fixed standard Anthropic API; one cached planner; no alternate provider.",
        "Cloud egress: named Anthropic Claude Haiku 5.5 planner (claude-haiku-5-5).",
        "Data potentially leaving the device to the named cloud planner:",
        "trusted goal text (secret-masked and truncated up to 2048 chars)",
        "slot fields/content: query [text, origin=user] -> secret-masked value up to 1024 chars may leave",
        "redacted safe observation:",
    ):
        assert marker in natural_trusted, (marker, natural_trusted)
    for secret in (natural_goal, natural_query):
        assert secret not in natural_trusted, secret
    assert "Goal (input hidden" not in natural_redirected
    assert "Cloud egress:" not in natural_redirected
    assert "Allowed operations:" not in natural_redirected
    assert "Slot fields/content" not in natural_redirected
    for secret in (natural_goal, natural_query):
        assert secret not in natural_redirected, secret


@linux_cli
def test_cli_refuses_piped_invocation_and_workspace_inside_state_root(tmp_path: Path) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    env = _cli_env(state, home=tmp_path / "home", path="/nonexistent")
    piped = _run_cli(
        [
            "skill",
            "run",
            "workspace.create_draft",
            "--workspace",
            str(workspace),
            "--json",
        ],
        env=env,
        input_text="goal\ndrafts/x.txt\nbody\nrun\n",
    )
    payload = _parse_json_stdout(piped)
    assert piped.returncode == EXIT_INVALID
    assert payload["error"] == "invalid_invocation"
    assert "foreground TTY" in payload["reason"]
    assert "pipes or files" in str(payload["remediation"])
    assert not workspace.exists()

    piped_natural = _run_cli(
        ["run", "--profile", "workspace", "--workspace", str(workspace), "--json"],
        env=env,
        input_text="goal\ndrafts/x.txt\nbody\nrun\n",
    )
    natural_payload = _parse_json_stdout(piped_natural)
    assert piped_natural.returncode == EXIT_INVALID
    assert "foreground TTY" in natural_payload["reason"]

    inside_state = state / "inside-workspace"
    inside = _run_cli_pty(
        [
            "skill",
            "run",
            "workspace.create_draft",
            "--workspace",
            str(inside_state),
            "--account",
            "operator-local",
            "--json",
        ],
        env=env,
        interactions=[
            (b"Goal (input hidden", b"Make a draft\n"),
            (b"Enter draft path below drafts/", b"drafts/nope.txt\n"),
            (b"Enter draft body text", b"body\n"),
            (b"Type 'run' to start", b"run\n"),
        ],
    )
    inside_payload = _pty_cli_payload(inside)
    assert inside.exit_code == EXIT_INVALID
    assert inside_payload["exit_code"] == EXIT_INVALID
    assert "outside the private state directory" in inside_payload["reason"]
    assert not (inside_state / "drafts" / "nope.txt").exists()
    assert not inside_state.exists()


# ---------------------------------------------------------------------------
# 3. Real disposable Chromium loopback orders skill
# ---------------------------------------------------------------------------


@linux_cli
@pytest.mark.browser
@pytest.mark.allow_loopback
def test_orders_search_cli_real_chromium_loopback_fixture(tmp_path: Path) -> None:
    case = find_case("d01")
    fixture = start(case)
    try:
        handle = fixture.public_handle()
        origin = handle.scope.origins[0]
        query = case.slot_text("query")
        state = tmp_path / "state"
        home = tmp_path / "home"
        home.mkdir(mode=0o700)
        env = _cli_env(state, home=home, path="/nonexistent")
        result = _run_cli_pty(
            [
                "skill",
                "run",
                "orders.search",
                "--origin",
                origin,
                "--headless",
                "--json",
            ],
            env=env,
            interactions=[
                (b"Goal (input hidden", b"Find the matching order\n"),
                (b"Enter order query (input hidden)", f"{query}\n".encode()),
                (b"Type 'run' to start", b"run\n"),
            ],
        )
        assert result.exit_code == EXIT_VERIFIED, (result.stdout, result.stderr)
        payload = _pty_cli_payload(result)
        assert payload["status"] == "VERIFIED"
        assert payload["skill"] == "orders.search"
        assert payload["profile"] == "orders"
        assert payload["exit_code"] == EXIT_VERIFIED
        assert payload["planner_calls"] == 0
        assert payload["provider_requests"] == 0
        assert payload["estimated_cost_micro_usd"] == 0
        assert payload["confirmed_cost_micro_usd"] == 0
        assert [(v["check_id"], v["state"]) for v in payload["verdicts"]] == [
            ("orders_search_reader.query", "pass")
        ]
        assert len(payload["receipts"]) == 2
        assert all(item["state"] == "VERIFIED" for item in payload["receipts"])
        events = fixture.events()
        assert [event["kind"] for event in events] == ["search"]
        assert not any(event["kind"] in ("select", "selection_checked") for event in events)
        after_state = fixture.build_state()
        assert cast(dict[str, Any], after_state["orders"])["selection"] is None
        stderr_text = result.stderr.decode("utf-8")
        for line in stderr_text.splitlines():
            if "Enter order query (input hidden):" in line:
                after_prompt = line.split("Enter order query (input hidden):", 1)[1]
                assert after_prompt.strip() == "", line
            assert line.strip() != query
        assert "Find the matching order" not in result.stdout.decode("utf-8")
    finally:
        fixture.teardown()
    assert not fixture.root.exists()


# ---------------------------------------------------------------------------
# 4. Natural-language mock path and missing provider credential block
# ---------------------------------------------------------------------------


def test_natural_language_mock_planner_verifies_without_provider_or_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    paths = resolve_operator_paths(state)
    planner = _SkillProposalPlanner("workspace.create_draft")

    def _unexpected_key_load(_keychain: Any) -> str | None:
        raise AssertionError("injected planner path must not load a provider credential")

    import deskagent.planner as planner_module

    def _blocked_planner(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("injected planner path must not construct AnthropicPlanner")

    monkeypatch.setattr(operator_session, "_load_operator_api_key", _unexpected_key_load)
    monkeypatch.setattr(planner_module, "AnthropicPlanner", _blocked_planner)
    monkeypatch.setattr(socket, "socket", _blocked_network_socket)
    monkeypatch.setattr(socket, "create_connection", _blocked_connect)

    session = OperatorSession(
        paths,
        profile_name="workspace",
        workspace=str(workspace),
        account="operator-local",
        mode="tty",
        planner=planner,
        keychain=FakeKeychain(),
        require_foreground_tty=False,
        install_sigint=False,
        control_socket=False,
        output=io.StringIO(),
    )
    outcome = asyncio.run(
        session.run(
            goal="Create a draft from a natural language request",
            slots={"dest": "drafts/mock-natural.txt", "body": "mock natural body"},
        )
    )
    assert outcome.status == "VERIFIED"
    assert outcome.exit_code == EXIT_VERIFIED
    assert outcome.reason == "task_verified"
    assert planner.calls == 1
    assert planner.contexts
    assert planner.contexts[0].skill_ids == ("workspace.create_draft",)
    assert outcome.payload["planner_calls"] == 1
    assert outcome.payload["provider_requests"] <= 1
    assert outcome.payload["estimated_cost_micro_usd"] == 0
    assert outcome.payload["confirmed_cost_micro_usd"] == 0
    assert outcome.payload["skill"] == "workspace.create_draft"
    assert (workspace / "drafts" / "mock-natural.txt").read_bytes() == b"mock natural body"


def test_natural_run_without_provider_key_blocks_before_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    paths = resolve_operator_paths(state)
    session = OperatorSession(
        paths,
        profile_name="workspace",
        workspace=str(workspace),
        account="operator-local",
        mode="tty",
        keychain=FakeKeychain(),
        require_foreground_tty=False,
        install_sigint=False,
        control_socket=False,
        output=io.StringIO(),
    )
    driver_built = False

    def _blocked_build_driver(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal driver_built
        driver_built = True
        raise AssertionError("driver must not launch without a provider credential")

    monkeypatch.setattr(session, "_build_driver", _blocked_build_driver)
    outcome = asyncio.run(
        session.run(
            goal="Create a draft without a provider key",
            slots={"dest": "drafts/blocked.txt", "body": "must not be written"},
        )
    )
    assert driver_built is False
    assert outcome.status == "BLOCKED"
    assert outcome.exit_code == EXIT_BLOCKED
    assert outcome.reason == "provider_credentials_unavailable"
    assert outcome.payload["state"] == "blocked"
    assert outcome.payload["exit_code"] == EXIT_BLOCKED
    assert outcome.payload.get("dispatches", 0) == 0
    assert not (workspace / "drafts" / "blocked.txt").exists()


@linux_cli
def test_cli_natural_run_without_provider_key_blocks_while_skill_succeeds(tmp_path: Path) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    # The CLI maps the same block to exit 3; a reviewed local skill still works.
    env = _cli_env(state, home=tmp_path / "home", path="/nonexistent")
    natural = _run_cli_pty(
        [
            "run",
            "--profile",
            "workspace",
            "--workspace",
            str(workspace),
            "--json",
        ],
        env=env,
        interactions=[
            (b"Goal (input hidden", b"Natural goal without key\n"),
            (b"Enter draft path below drafts/", b"drafts/cli-natural-blocked.txt\n"),
            (b"Enter draft body text", b"blocked body\n"),
            (b"Type 'run' to start", b"run\n"),
        ],
    )
    natural_payload = _pty_cli_payload(natural)
    assert natural.exit_code == EXIT_BLOCKED
    assert natural_payload["status"] == "BLOCKED"
    assert natural_payload["reason"] == "provider_credentials_unavailable"
    assert natural_payload["exit_code"] == EXIT_BLOCKED
    assert not (workspace / "drafts" / "cli-natural-blocked.txt").exists()

    skill = _run_cli_pty(
        [
            "skill",
            "run",
            "workspace.create_draft",
            "--workspace",
            str(workspace),
            "--account",
            "operator-local",
            "--json",
        ],
        env=env,
        interactions=[
            (b"Goal (input hidden", b"Local skill still works\n"),
            (b"Enter draft path below drafts/", b"drafts/local-ok.txt\n"),
            (b"Enter draft body text", b"local body\n"),
            (b"Type 'run' to start", b"run\n"),
        ],
    )
    skill_payload = _pty_cli_payload(skill)
    assert skill.exit_code == EXIT_VERIFIED
    assert skill_payload["status"] == "VERIFIED"
    assert (workspace / "drafts" / "local-ok.txt").read_bytes() == b"local body"


# ---------------------------------------------------------------------------
# 5. Approval surface, cancellations, latency and runtime zero side effects
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approval_tty_display_escaping_challenge_and_termios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = _CapturePrompts(monkeypatch)
    _scope, task, controller, authority, intent, decision = _make_commit_fixture()
    terminal = _PtyTerminal()
    try:
        surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="tty",
            input_fd=terminal.slave,
            output=terminal.slave,
            require_foreground_tty=False,
        )
        before = _terminal_settings(terminal.slave)
        task_handle = asyncio.create_task(surface.request_approval(intent, decision))
        prompt_output, code = await _wait_approval_prompt(terminal)
        decoded = prompt_output.decode("utf-8")
        assert "=== DeskAgent trusted local confirmation ===" in decoded
        assert "Operation: click:n2" in decoded
        assert "Account: tenant-test" in decoded
        assert "Recipient: evil\\u202e@example.test" in decoded
        assert "Target: Send \\u202e payment" in decoded
        assert "Diff: —" in decoded
        assert "Amount: —" in decoded
        assert "Resolved values: recipient=evil\\u202e@example.test" in decoded
        assert "Resource version: 1" in decoded
        assert "Policy revision: 1" in decoded
        assert f"Task: {task.id}" in decoded
        assert "Epoch: 0" in decoded
        assert f"Type exactly: approve {code}" in decoded
        assert "Or type: deny" in decoded
        assert "Enter alone never confirms" in decoded
        assert "\x1b" not in decoded
        assert "\u202e" not in decoded
        assert "\x07" not in decoded

        # Enter alone never approves; a wrong challenge is rejected.
        terminal.write(b"\n")
        alone = await terminal.read_until(b"Enter alone does not approve.")
        assert b"Enter alone does not approve." in alone
        assert not task_handle.done()
        terminal.write(b"approve ZZZZZZ\n")
        mismatch = await terminal.read_until(b"Challenge did not match.")
        assert b"Challenge did not match." in mismatch
        assert not task_handle.done()
        terminal.write(f"approve {code}\n".encode("ascii"))
        approval = await asyncio.wait_for(task_handle, timeout=2.0)
        assert isinstance(approval, Approval)
        assert approval.display.operation == "click:n2"
        assert approval.display.account == "tenant-test"
        assert approval.display.recipient == "evil\x1b[31m\u202e@example.test"
        assert approval.display.target == "Send \u202e payment"
        assert approval.used is False
        assert len(capture.prompts) == 1
        with pytest.raises(ApprovalError):
            authority.confirm_approval(capture.prompts[0], approved=True)
        final_output = await terminal.drain()
        assert b"[approval recorded: approved locally]" in final_output
        assert _terminal_settings(terminal.slave) == before
        p95 = surface.ack_p95_ns()
        assert p95 is not None and p95 <= 100_000_000
    finally:
        terminal.close()

    # The shared sanitizer escapes both ESC and bidi even outside masked display.
    escaped = escape_terminal_text("x\x1b[31m\u202e\x07")
    assert escaped == "x\\x1b[31m\\u202e\\x07"


@pytest.mark.asyncio
async def test_approval_tty_denial_ctrl_c_escape_and_cancel_invalidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def run_case(kind: str) -> tuple[str | None, bool, bool, list[ApprovalPrompt]]:
        capture = _CapturePrompts(monkeypatch)
        scope, task, controller, authority, intent, decision = _make_commit_fixture()
        del scope, task
        terminal = _PtyTerminal()
        try:
            surface = OperatorApprovalSurface(
                controller,
                authority,
                mode="tty",
                input_fd=terminal.slave,
                output=terminal.slave,
                require_foreground_tty=False,
            )
            before = _terminal_settings(terminal.slave)
            handle = asyncio.create_task(surface.request_approval(intent, decision))
            _output, code = await _wait_approval_prompt(terminal)
            if kind == "deny":
                terminal.write(b"deny\n")
                result = await asyncio.wait_for(handle, timeout=2.0)
                assert result is None
                output = await terminal.drain()
                assert b"denied locally" in output
            elif kind == "ctrl_c":
                terminal.write(b"\x03")
                result = await asyncio.wait_for(handle, timeout=2.0)
                assert result is None
                output = await terminal.drain()
                assert b"[approval closed: stopped]" in output
                assert controller.stopped is True
                assert controller.reason == StopReason.CTRL_C
            elif kind == "escape":
                terminal.write(b"\x1b")
                result = await asyncio.wait_for(handle, timeout=2.0)
                assert result is None
                output = await terminal.drain()
                assert b"[approval closed: stopped]" in output
                assert controller.stopped is True
                assert controller.reason == StopReason.USER_ESCAPE
            else:
                handle.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await handle
                output = await terminal.drain()
                assert b"[approval closed: cancelled]" in output
                result = None
                # A late reply after cancellation cannot revive the prompt.
                terminal.write(f"approve {code}\n".encode("ascii"))
                await asyncio.sleep(0.05)
                assert handle.cancelled()
            assert _terminal_settings(terminal.slave) == before
            assert len(capture.prompts) == 1
            with pytest.raises(ApprovalError):
                authority.confirm_approval(capture.prompts[0], approved=True)
            assert surface.ack_p95_ns() is None or isinstance(surface.ack_p95_ns(), int)
            return (
                result.status if isinstance(result, Approval) else None,
                controller.stopped,
                True,
                capture.prompts,
            )
        finally:
            terminal.close()

    for kind in ("deny", "ctrl_c", "escape", "cancel"):
        result_status, stopped, restored, prompts = await run_case(kind)
        assert result_status is None
        assert restored is True
        assert len(prompts) == 1
        if kind in ("ctrl_c", "escape"):
            assert stopped is True
        elif kind == "cancel":
            assert stopped is False


@pytest.mark.asyncio
async def test_approval_tty_100_acknowledgements_p95_under_100ms() -> None:
    scope, task, controller, authority, _intent, _decision = _make_commit_fixture()
    terminal = _PtyTerminal()
    try:
        surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="tty",
            input_fd=terminal.slave,
            output=terminal.slave,
            require_foreground_tty=False,
        )
        before = _terminal_settings(terminal.slave)
        for index in range(100):
            intent, decision = _fresh_commit_decision(scope, task, controller, authority)
            handle = asyncio.create_task(surface.request_approval(intent, decision))
            _output, code = await _wait_approval_prompt(terminal)
            terminal.write(f"approve {code}\n".encode("ascii"))
            approval = await asyncio.wait_for(handle, timeout=2.0)
            assert isinstance(approval, Approval), index
            await terminal.drain()
        assert len(surface.ack_latency_samples_ns) == 100
        p95 = surface.ack_p95_ns()
        assert p95 is not None and p95 <= 100_000_000, p95
        present_p95 = surface.present_p95_ns()
        assert present_p95 is not None and present_p95 <= 100_000_000, present_p95
        assert _terminal_settings(terminal.slave) == before
    finally:
        terminal.close()


@pytest.mark.asyncio
async def test_linux_approval_redirected_output_fails_closed_and_never_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = _CapturePrompts(monkeypatch)
    _scope, task, controller, authority, intent, decision = _make_commit_fixture()
    del task
    terminal = _PtyTerminal()
    sink = io.StringIO()
    real_open = os.open

    def deny_control_terminal(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if os.fspath(path) == "/dev/tty":
            raise PermissionError("no controlling terminal")
        return real_open(path, flags, *args, **kwargs)

    try:
        monkeypatch.setattr(os, "open", deny_control_terminal)
        surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="tty",
            input_fd=terminal.slave,
            output=sink,
            require_foreground_tty=False,
        )
        result = await asyncio.wait_for(surface.request_approval(intent, decision), timeout=2.0)
        assert result is None
        assert sink.getvalue() == ""
        assert "Type exactly" not in sink.getvalue()
        assert len(capture.prompts) == 1
        with pytest.raises(ApprovalError):
            authority.confirm_approval(capture.prompts[0], approved=True)
    finally:
        terminal.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
def test_linux_approval_redirected_stderr_displays_on_controlling_tty(
    tmp_path: Path,
) -> None:
    redirect_file = tmp_path / "redirected-stderr.txt"
    script = "\n".join(
        [
            "import asyncio, os, sys",
            "from tests.integration.test_operator import _make_commit_fixture",
            "from deskagent.operator.approval import OperatorApprovalSurface",
            "_scope, _task, controller, authority, intent, decision = _make_commit_fixture()",
            "fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)",
            "os.dup2(fd, 2)",
            "os.close(fd)",
            "sys.stderr = os.fdopen(2, 'w', buffering=1)",
            "async def main():",
            "    surface = OperatorApprovalSurface(controller, authority, mode='tty', input_fd=0, output=sys.stderr, require_foreground_tty=True)",
            "    approval = await surface.request_approval(intent, decision)",
            "    print('RESULT:' + ('APPROVED' if approval is not None else 'NONE'), flush=True)",
            "asyncio.run(main())",
        ]
    )
    env = _base_env(home=tmp_path / "home", path=os.environ.get("PATH", "/usr/bin:/bin"))
    env["PYTHONPATH"] = f"{REPO_ROOT}{os.pathsep}{SRC_DIR}"
    pid, master = pty.fork()
    if pid == 0:  # pragma: no cover - child process
        os.execvpe(
            sys.executable,
            [sys.executable, "-c", script, str(redirect_file)],
            env,
        )
    os.set_blocking(master, False)
    output = bytearray()
    code_sent: str | None = None
    status: int | None = None
    deadline = time.monotonic() + 12.0
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([master], [], [], 0.05)
            if ready:
                try:
                    chunk = os.read(master, 4096)
                except (BlockingIOError, OSError):
                    chunk = b""
                if chunk:
                    output.extend(chunk)
            if code_sent is None:
                match = re.search(rb"Type exactly: approve ([0-9A-F]{6})", bytes(output))
                if match is not None:
                    code_sent = match.group(1).decode("ascii")
                    os.write(master, f"approve {code_sent}\n".encode("ascii"))
            if code_sent is not None and b"RESULT:" in output:
                break
            done, raw_status = os.waitpid(pid, os.WNOHANG)
            if done:
                status = os.waitstatus_to_exitcode(raw_status)
                break
        if status is None:
            wait_deadline = time.monotonic() + 1.0
            while time.monotonic() < wait_deadline:
                done, raw_status = os.waitpid(pid, os.WNOHANG)
                if done:
                    status = os.waitstatus_to_exitcode(raw_status)
                    break
                time.sleep(0.01)
            if status is None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, 9)
                _, raw_status = os.waitpid(pid, 0)
                status = os.waitstatus_to_exitcode(raw_status)
        if code_sent is None:
            # Drain once more in case the output was buffered in the pty.
            for _ in range(4):
                with contextlib.suppress(OSError):
                    output.extend(os.read(master, 4096))
                if b"Type exactly: approve" in output:
                    break
                time.sleep(0.05)
    finally:
        with contextlib.suppress(OSError):
            os.close(master)
    rendered = bytes(output).decode("utf-8", "replace")
    assert status == 0, (rendered, redirect_file.read_text(encoding="utf-8"))
    assert code_sent is not None, rendered
    assert "Type exactly: approve" in rendered
    assert "RESULT:APPROVED" in rendered
    redirected = redirect_file.read_text(encoding="utf-8")
    assert "DeskAgent trusted local confirmation" not in redirected
    assert "Type exactly" not in redirected
    assert code_sent not in redirected
    assert "APPROVED" not in redirected


class _FakeMacBridge:
    def __init__(
        self,
        response: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        *,
        block: threading.Event | None = None,
        error: Exception | None = None,
    ) -> None:
        self.response = response
        self.block = block
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.notifications: list[tuple[str, dict[str, Any]]] = []
        self.release = threading.Event()

    def call(
        self, kind: str, body: Mapping[str, Any], *, timeout_s: float = 35.0
    ) -> Mapping[str, Any]:
        del timeout_s
        self.calls.append((kind, dict(body)))
        if self.error is not None:
            raise self.error
        if self.block is not None:
            self.block.wait(2.0)
        if self.response is None:
            return {}
        return dict(self.response(body))

    def notify(self, kind: str, body: Mapping[str, Any]) -> None:
        self.notifications.append((kind, dict(body)))


@pytest.mark.asyncio
async def test_mac_approval_surface_approval_rejection_and_cancel_events() -> None:
    scope, task, controller, authority, intent, decision = _make_commit_fixture()
    del scope, task

    def valid_response(body: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "nonce_sha256": body["nonce_sha256"],
            "prompt_id": body["prompt_id"],
            "display_sha256": body["display_sha256"],
            "approved": True,
            "expired": False,
            "epoch": decision.epoch,
        }

    def mutation_handler(
        mutation: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
        def handler(body: Mapping[str, Any]) -> Mapping[str, Any]:
            return mutation(valid_response(body))

        return handler

    def bad_nonce(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "nonce_sha256": "0" * 64}

    def bad_prompt(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "prompt_id": "other-prompt"}

    def bad_ok(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "ok": False}

    def bad_approved(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "approved": "yes"}

    def denied(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "approved": False}

    def expired(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "expired": True}

    def wrong_epoch(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "epoch": decision.epoch + 5}

    def bad_display_digest(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "display_sha256": "0" * 64}

    def missing_display_digest(answer: dict[str, Any]) -> dict[str, Any]:
        result = dict(answer)
        result.pop("display_sha256", None)
        return result

    def malformed_epoch(answer: dict[str, Any]) -> dict[str, Any]:
        return {**answer, "epoch": str(decision.epoch)}

    bridge = _FakeMacBridge(valid_response)
    surface = OperatorApprovalSurface(
        controller,
        authority,
        mode="mac",
        bridge=bridge,
        require_foreground_tty=False,
    )
    approval = await surface.request_approval(intent, decision)
    assert isinstance(approval, Approval)
    assert approval.display.operation == "click:n2"
    assert len(bridge.calls) == 1
    kind, body = bridge.calls[0]
    assert kind == "approve"
    assert body["prompt_id"]
    assert len(str(body["nonce_sha256"])) == 64
    assert body["display"]["account"] == "tenant-test"
    assert body["display"]["recipient"] == "evil\\u202e@example.test"
    assert body["display"]["target"] == "Send \\u202e payment"
    raw_body = json.dumps(body, ensure_ascii=False)
    assert "\x1b" not in raw_body and "\u202e" not in raw_body
    assert body["display_sha256"] == canonical_approval_digest(body["display"])
    assert body["expires_ns"] > 0
    assert surface.ack_p95_ns() is not None
    assert approval.display.recipient == "evil\x1b[31m\u202e@example.test"
    assert approval.display.target == "Send \u202e payment"

    # Mismatched nonce, mismatched prompt, digest/epoch echo and malformed responses all fail closed.
    for mutation in (
        bad_nonce,
        bad_prompt,
        bad_ok,
        bad_approved,
        bad_display_digest,
        missing_display_digest,
        malformed_epoch,
    ):
        bad_bridge = _FakeMacBridge(mutation_handler(mutation))
        bad_surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="mac",
            bridge=bad_bridge,
            require_foreground_tty=False,
        )
        fresh_intent, fresh_decision = _fresh_commit_decision(
            *_fresh_commit_context(controller, authority)
        )
        assert await bad_surface.request_approval(fresh_intent, fresh_decision) is None

    for mutation in (denied, expired, wrong_epoch):
        deny_bridge = _FakeMacBridge(mutation_handler(mutation))
        deny_surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="mac",
            bridge=deny_bridge,
            require_foreground_tty=False,
        )
        fresh_intent, fresh_decision = _fresh_commit_decision(
            *_fresh_commit_context(controller, authority)
        )
        assert await deny_surface.request_approval(fresh_intent, fresh_decision) is None

    # A bridge error surfaces and sends approval_cancel; cancellation also sends it.
    events: list[tuple[str, Mapping[str, Any]]] = []
    error_bridge = _FakeMacBridge(error=RuntimeError("host failed"))
    error_surface = OperatorApprovalSurface(
        controller,
        authority,
        mode="mac",
        bridge=error_bridge,
        notify_host=lambda kind, body: events.append((kind, dict(body))),
        require_foreground_tty=False,
    )
    fresh_intent, fresh_decision = _fresh_commit_decision(
        *_fresh_commit_context(controller, authority)
    )
    with pytest.raises(ApprovalSurfaceError):
        await error_surface.request_approval(fresh_intent, fresh_decision)
    assert any(kind == "event" and body.get("type") == "approval_cancel" for kind, body in events)

    gate = threading.Event()
    cancel_bridge = _FakeMacBridge(valid_response, block=gate)
    cancel_events: list[tuple[str, Mapping[str, Any]]] = []
    cancel_surface = OperatorApprovalSurface(
        controller,
        authority,
        mode="mac",
        bridge=cancel_bridge,
        notify_host=lambda kind, body: cancel_events.append((kind, dict(body))),
        require_foreground_tty=False,
    )
    fresh_intent, fresh_decision = _fresh_commit_decision(
        *_fresh_commit_context(controller, authority)
    )
    task_handle = asyncio.create_task(cancel_surface.request_approval(fresh_intent, fresh_decision))
    for _ in range(200):
        if cancel_bridge.calls:
            break
        await asyncio.sleep(0.005)
    assert cancel_bridge.calls
    task_handle.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task_handle
    gate.set()
    assert any(
        kind == "event" and body.get("type") == "approval_cancel" and body.get("prompt_id")
        for kind, body in cancel_events
    )


def test_shared_canonical_approval_display_vector_python_and_swift() -> None:
    fixture_path = REPO_ROOT / "tests" / "fixtures" / "approval_display_vector.json"
    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert fixture["v"] == 1
    display = fixture["display"]
    assert fixture["display_sha256"] == (
        "bb6cd4e6dd6bc3b64ee8976301e2c4a098eeed8bdbce56d29fa751256e41931b"
    )
    assert mask_approval_display(display) == display
    assert canonical_approval_digest(display) == fixture["display_sha256"]

    # Numeric normalization must make 1.0/0.0/-0.0 and the equivalent integer
    # values canonicalize identically (both Python and Swift use this rule).
    def normalize_numbers(value: Any) -> Any:
        if isinstance(value, bool) or value is None:
            return value
        if isinstance(value, float):
            return int(value) if value.is_integer() and abs(value) <= 2**53 else value
        if isinstance(value, list):
            return [normalize_numbers(item) for item in value]
        if isinstance(value, dict):
            return {key: normalize_numbers(item) for key, item in value.items()}
        return value

    integer_display = normalize_numbers(copy.deepcopy(display))
    assert canonical_approval_digest(integer_display) == fixture["display_sha256"]
    assert integer_display["resolved_values"]["float_negzero"] == 0
    assert integer_display["resolved_values"]["float_one"] == 1

    approval_swift = (REPO_ROOT / "mac" / "DeskAgent" / "Approval.swift").read_text(
        encoding="utf-8"
    )
    bridge_swift = (REPO_ROOT / "mac" / "DeskAgent" / "Bridge.swift").read_text(encoding="utf-8")
    assert fixture["display_sha256"] in approval_swift
    assert "canonicalVectorSelfTest" in approval_swift
    assert "d == floor(d) && d >= -9_007_199_254_740_992.0" in approval_swift
    assert 'Data("I\\(Int64(d))".utf8)' in approval_swift
    assert "ApprovalController.canonicalVectorSelfTest()" in bridge_swift


@pytest.mark.asyncio
async def test_mac_display_masking_canaries_nested_types_and_confirmation_echo() -> None:
    canary_pattern = "CANARY_SECRET_DISPLAY_42"
    canary_registered = "LOCAL-CANARY-9F3A"
    register_local_secret(canary_registered)
    try:
        source: dict[str, Any] = {
            "operation": "click:n2",
            "account": "tenant-exact",
            "recipient": f"CANARY_SECRET_RECIPIENT_42 {canary_pattern}",
            "target": "Send \u202e payment exact",
            "diff": f"token=sk-{canary_pattern}",
            "amount": "$12.34",
            "resolved_values": {
                "nested": {
                    "label": canary_registered,
                    "count": 3,
                    "enabled": True,
                    "none": None,
                    "items": ["exact", canary_pattern, 7],
                },
                "record": 102,
                "CANARY_SECRET_KEY": "hidden-key-value",
            },
            "resource_version": 7,
            "policy_revision": 3,
            "task_id": "task-exact",
            "epoch": 2,
        }
        original = copy.deepcopy(source)
        masked = mask_approval_display(source)
        assert source == original
        assert masked["account"] == "tenant-exact"
        assert masked["target"] == "Send \\u202e payment exact"
        assert masked["amount"] == "$12.34"
        assert masked["resource_version"] == 7 and type(masked["resource_version"]) is int
        assert masked["policy_revision"] == 3 and masked["epoch"] == 2
        nested = masked["resolved_values"]["nested"]
        assert nested["label"] == "[REDACTED]"
        assert nested["count"] == 3 and type(nested["count"]) is int
        assert nested["enabled"] is True and nested["none"] is None
        assert nested["items"][0] == "exact"
        assert nested["items"][1] == "[REDACTED]"
        assert nested["items"][2] == 7 and type(nested["items"][2]) is int
        assert masked["resolved_values"]["record"] == 102
        assert "[REDACTED]" in masked["resolved_values"]
        encoded = json.dumps(masked, ensure_ascii=False)
        assert canary_pattern not in encoded and canary_registered not in encoded
        assert "\x1b" not in encoded and "\u202e" not in encoded
        digest = canonical_approval_digest(masked)
        assert len(digest) == 64 and digest == canonical_approval_digest(masked)
        body = build_approval_body(
            source,
            prompt_id="prompt-exact",
            nonce_sha256="a" * 64,
            expires_ns=123456,
            operation_digest="opdigest",
            intent_digest="intdigest",
        )
        assert body["display"] == masked and body["display_sha256"] == digest
        assert canary_pattern not in json.dumps(body, ensure_ascii=False)
        assert canary_registered not in json.dumps(body, ensure_ascii=False)

        scope, task, controller, authority, intent, decision = _make_commit_fixture(
            recipient_value=canary_pattern
        )
        del scope, task
        prompt = begin_approval(intent, decision=decision, authority=authority)
        prompt_body = approval_prompt_body(prompt)
        assert prompt_body["display"]["account"] == "tenant-test"
        assert prompt_body["display"]["recipient"] == "[REDACTED]"
        assert prompt_body["display"]["resolved_values"]["recipient"] == "[REDACTED]"
        assert canary_pattern not in json.dumps(prompt_body, ensure_ascii=False)
        assert prompt.display.recipient == canary_pattern
        assert prompt_body["display_sha256"] == canonical_approval_digest(prompt_body["display"])

        def echo_response(body: Mapping[str, Any]) -> dict[str, Any]:
            return {
                "ok": True,
                "nonce_sha256": body["nonce_sha256"],
                "prompt_id": body["prompt_id"],
                "display_sha256": body["display_sha256"],
                "approved": True,
                "expired": False,
                "epoch": body["display"]["epoch"],
            }

        bridge = _FakeMacBridge(echo_response)
        surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="mac",
            bridge=bridge,
            require_foreground_tty=False,
        )
        approval = await surface.request_approval(intent, decision)
        assert isinstance(approval, Approval)
        assert approval.display.recipient == canary_pattern
        _kind, sent_body = bridge.calls[0]
        assert canary_pattern not in json.dumps(sent_body, ensure_ascii=False)
        assert sent_body["display"]["account"] == "tenant-test"
        assert sent_body["display"]["target"] == "Send \\u202e payment"
        assert sent_body["display"]["resolved_values"]["recipient"] == "[REDACTED]"

        fresh_intent, fresh_decision = _fresh_commit_decision(
            *_fresh_commit_context(controller, authority)
        )
        confirm_bridge = _FakeMacBridge(echo_response)
        confirm_surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="mac",
            bridge=confirm_bridge,
            require_foreground_tty=False,
        )
        assert (
            await confirm_surface.request_confirmation(
                fresh_intent, fresh_decision, SimpleNamespace(requires_confirmation=True)
            )
            is True
        )
        _kind, confirm_body = confirm_bridge.calls[0]
        assert confirm_body["display_sha256"] == canonical_approval_digest(confirm_body["display"])
        assert confirm_body["display"]["account"] == "tenant-test"
        assert "\x1b" not in json.dumps(confirm_body, ensure_ascii=False)

        bad_echo_bridge = _FakeMacBridge(
            lambda body: {**echo_response(body), "display_sha256": "0" * 64}
        )
        bad_echo_surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="mac",
            bridge=bad_echo_bridge,
            require_foreground_tty=False,
        )
        other_intent, other_decision = _fresh_commit_decision(
            *_fresh_commit_context(controller, authority)
        )
        assert (
            await bad_echo_surface.request_confirmation(
                other_intent, other_decision, SimpleNamespace(requires_confirmation=True)
            )
            is False
        )
    finally:
        clear_local_secrets()


def _fresh_commit_context(
    controller: StopController, authority: PermitAuthority
) -> tuple[Scope, Task, StopController, PermitAuthority]:
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="tenant-test",
        roots=[],
        origins=["https://example.com"],
        windows=[],
        policy_rev=1,
    )
    task = Task(
        v=1,
        id=new_uuid4(),
        profile="base",
        goal="ticket 12 fresh commit",
        scope_id=scope.id,
        slots={
            "value": Slot(kind=SlotKind.TEXT, value="hello", origin=SlotOrigin.USER),
            "recipient": Slot(
                kind=SlotKind.TEXT,
                value="evil\x1b[31m\u202e@example.test",
                origin=SlotOrigin.USER,
            ),
        },
        checks=[
            Check(
                reader="reader1",
                subject="subject:1",
                field="value",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=["click", "fill", "inspect"],
        deadline_ms=30_000,
    )
    return scope, task, controller, authority


@pytest.mark.asyncio
async def test_blocked_and_stopped_approval_have_zero_runtime_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ports, task, driver, journal, controller, authority = _runtime_commit_ports(
        tmp_path, name="blocked-runtime", approval_provider=lambda _intent, _decision: None
    )
    try:
        report = await runtime_run(task, ports, controller)
        assert report.status.value == "BLOCKED"
        assert report.reason == "approval_required"
        assert driver.dispatch_count == 0
        assert driver.observe_count >= 1
        assert journal.list_receipts() == []
        assert authority.live_permit_count == 0
    finally:
        journal.close()

    capture = _CapturePrompts(monkeypatch)
    terminal = _PtyTerminal()
    ports, task, driver, journal, controller, authority = _runtime_commit_ports(
        tmp_path, name="stopped-runtime", approval_provider=None
    )
    try:
        surface = OperatorApprovalSurface(
            controller,
            authority,
            mode="tty",
            input_fd=terminal.slave,
            output=terminal.slave,
            require_foreground_tty=False,
        )
        ports.approval_provider = surface.request_approval
        before = _terminal_settings(terminal.slave)
        run_task = asyncio.create_task(runtime_run(task, ports, controller))
        prompt_output, code = await _wait_approval_prompt(terminal)
        assert b"Type exactly: approve " in prompt_output
        controller.trip(StopReason.STOP_COMMAND)
        report = await asyncio.wait_for(run_task, timeout=3.0)
        assert report.status.value == "CANCELLED"
        assert report.reason == "stop_latched"
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
        assert _terminal_settings(terminal.slave) == before
        assert len(capture.prompts) == 1
        with pytest.raises(ApprovalError):
            authority.confirm_approval(capture.prompts[0], approved=True)
        # A late reply after stop can never revive dispatch.
        terminal.write(f"approve {code}\n".encode("ascii"))
        await asyncio.sleep(0.05)
        assert driver.dispatch_count == 0
        assert journal.list_receipts() == []
        tail = await terminal.drain()
        assert b"[approval closed: cancelled]" in tail
    finally:
        journal.close()
        terminal.close()


# ---------------------------------------------------------------------------
# 6. Owner-only control socket, peer UID checks and stop from another process
# ---------------------------------------------------------------------------


def test_control_socket_permissions_peer_uid_bounded_commands_and_fence_order(
    short_tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_local_unix_sockets(monkeypatch)
    paths = resolve_operator_paths(short_tmp_path / "state")
    paths.root.mkdir(mode=0o700)
    os.chmod(paths.root, 0o700)
    paths.runtime_dir.mkdir(mode=0o700)
    os.chmod(paths.runtime_dir, 0o700)
    controller = StopController()
    events: list[str] = []
    controller.register_stop_hook("test-order", lambda: events.append("trip"))

    def status_provider() -> Mapping[str, Any]:
        return {
            "state": "running\x1b[31m\u202e",
            "status": "RUNNING",
            "profile": "workspace",
            "run_id": "run-safe-1",
            "goal": "RAW GOAL MUST NOT LEAK",
            "slots": {"body": "RAW BODY MUST NOT LEAK"},
        }

    server = OperatorControlServer(
        paths,
        controller,
        status_provider=status_provider,
        install_sigint=False,
    )
    server.start()
    try:
        assert stat.S_IMODE(paths.runtime_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(paths.stop_socket.stat().st_mode) == 0o600
        status = LocalControlClient(paths).request("status")
        assert status["v"] == 1 and status["ok"] is True
        assert status["command"] == "status"
        status_body = cast(dict[str, Any], status["status"])
        assert set(status_body) == {
            "state",
            "status",
            "profile",
            "run_id",
            "epoch",
            "pid",
            "active",
            "stopped",
        }
        assert "\x1b" not in str(status_body["state"])
        assert "\u202e" not in str(status_body["state"])
        assert "RAW GOAL" not in json.dumps(status)
        assert "RAW BODY" not in json.dumps(status)
        assert status_body["active"] is True and status_body["stopped"] is False
        assert status_body["pid"] == os.getpid()
        assert server.status_requests == 1

        # Mismatched peer UID fails closed with no stop state change.
        epoch_before = controller.epoch
        server._peer_uid_override = lambda _conn: os.geteuid() + 1
        raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        raw.settimeout(1.0)
        raw.connect(str(paths.stop_socket))
        # The refusal may arrive, and the socket close, before this is even sent.
        with contextlib.suppress(BrokenPipeError):
            raw.sendall(b'{"v":1,"command":"stop"}\n')
        unauthorized = json.loads(raw.recv(1024).decode("utf-8"))
        raw.close()
        assert unauthorized == {"v": 1, "ok": False, "error": "unauthorized_peer"}
        assert _controller_stopped(controller) is False
        assert controller.epoch == epoch_before
        assert server.stop_requests == 0
        assert server.rejected_requests == 1
        server._peer_uid_override = None

        def raw_request(payload: bytes) -> dict[str, Any]:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(1.0)
            sock.connect(str(paths.stop_socket))
            sock.sendall(payload)
            data = sock.recv(4096)
            sock.close()
            parsed = json.loads(data.decode("utf-8"))
            assert isinstance(parsed, dict)
            return cast(dict[str, Any], parsed)

        assert raw_request(b'{"v":1,"command":"exec"}\n') == {
            "v": 1,
            "ok": False,
            "error": "unsupported_command",
        }
        assert raw_request(b"{" + b" " * 1100 + b"}\n") == {
            "v": 1,
            "ok": False,
            "error": "message_too_large",
        }
        assert raw_request(b'{"v":1,"command":"status","extra":true}\n') == {
            "v": 1,
            "ok": False,
            "error": "unknown_field",
        }
        assert _controller_stopped(controller) is False

        # Stop fences the controller before writing the acknowledgement.
        stop = LocalControlClient(paths).request("stop")
        events.append("ack_received")
        assert events == ["trip", "ack_received"]
        assert stop["ok"] is True and stop["stopped"] is True
        assert stop["reason"] == "stop_command"
        assert stop["epoch"] == controller.epoch
        assert stop["fence_ns"] == controller.fence_ns
        assert _controller_stopped(controller) is True
        assert isinstance(controller.fence_ns, int) and controller.fence_ns > 0
        assert server.stop_requests == 1
    finally:
        server.close()
    assert not paths.stop_socket.exists()


def test_control_socket_slow_planner_stop_from_another_process_cancels_no_draft(
    short_tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _allow_local_unix_sockets(monkeypatch)
    state = short_tmp_path / "state"
    workspace = short_tmp_path / "workspace"
    home = short_tmp_path / "home"
    home.mkdir(mode=0o700)
    paths = resolve_operator_paths(state)
    planner = _SlowPlanner()
    session = OperatorSession(
        paths,
        profile_name="workspace",
        workspace=str(workspace),
        account="operator-local",
        mode="tty",
        planner=planner,
        keychain=FakeKeychain(),
        require_foreground_tty=False,
        install_sigint=False,
        control_socket=True,
        output=io.StringIO(),
    )
    outcome_holder: list[Any] = []
    errors: list[BaseException] = []

    def run_session() -> None:
        try:
            outcome_holder.append(
                asyncio.run(
                    session.run(
                        goal="Slow natural task that must be stopped",
                        slots={"dest": "drafts/stop.txt", "body": "must never be written"},
                    )
                )
            )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            errors.append(exc)

    thread = threading.Thread(target=run_session, name="operator-session-test", daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not planner.started.is_set():
            if errors:
                raise AssertionError(f"session failed before planner started: {errors!r}")
            time.sleep(0.01)
        assert planner.started.is_set(), "slow planner did not start"
        assert session.control_server is not None
        status = LocalControlClient(paths).request("status")
        status_body = cast(dict[str, Any], status["status"])
        assert status_body["profile"] == "workspace"
        assert status_body["run_id"]
        assert status_body["active"] is True and status_body["stopped"] is False
        assert "must never be written" not in json.dumps(status)
        assert "Slow natural task" not in json.dumps(status)

        # A mismatched peer cannot stop the active run.
        controller = session.controller
        assert controller is not None
        epoch_before = controller.epoch
        session.control_server._peer_uid_override = lambda _conn: os.geteuid() + 1
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(1.0)
        sock.connect(str(paths.stop_socket))
        # The refusal may arrive, and the socket close, before this is even sent.
        with contextlib.suppress(BrokenPipeError):
            sock.sendall(b'{"v":1,"command":"stop"}\n')
        refused = json.loads(sock.recv(1024).decode("utf-8"))
        sock.close()
        assert refused["error"] == "unauthorized_peer"
        assert _controller_stopped(controller) is False
        assert controller.epoch == epoch_before
        session.control_server._peer_uid_override = None

        # Stop from a separate CLI process/terminal over the owner-only socket.
        env = _cli_env(state, home=home, path="/usr/bin:/bin")
        stop_proc = _run_cli(["stop", "--json"], env=env, timeout=10.0)
        stop_payload = _parse_json_stdout(stop_proc)
        assert stop_proc.returncode == EXIT_VERIFIED, (stop_proc.stdout, stop_proc.stderr)
        assert stop_payload["ok"] is True
        assert stop_payload["stopped"] is True
        assert stop_payload["command"] == "stop"
        assert stop_payload["epoch"] >= 1
        assert stop_payload["fence_ns"] > 0
        assert stop_payload["exit_code"] == EXIT_VERIFIED

        thread.join(timeout=8.0)
        assert not thread.is_alive(), "session did not exit after stop"
        assert not errors, errors
        assert len(outcome_holder) == 1
        outcome = outcome_holder[0]
        assert outcome.status == "CANCELLED"
        assert outcome.exit_code == EXIT_CANCELLED
        assert outcome.reason == "stop_latched"
        assert outcome.payload["exit_code"] == EXIT_CANCELLED
        assert not (workspace / "drafts" / "stop.txt").exists()
        assert not paths.stop_socket.exists()
        last = read_last_status(paths)
        assert last is not None
        assert last["status"] == "CANCELLED"
        assert last["exit_code"] == EXIT_CANCELLED
        assert "must never be written" not in json.dumps(last)
        assert "Slow natural task" not in json.dumps(last)
        status_after = _run_cli(["status", "--json"], env=env)
        status_after_payload = _parse_json_stdout(status_after)
        assert status_after.returncode == EXIT_VERIFIED
        assert status_after_payload["active"] is False
        assert status_after_payload["status"] == "CANCELLED"
        assert status_after_payload["exit_code"] == EXIT_CANCELLED
    finally:
        planner.release.set()
        if session.controller is not None:
            with contextlib.suppress(Exception):
                session.stop("test_cleanup")
        thread.join(timeout=2.0)
        if thread.is_alive():
            # The session loop exits promptly after stop; avoid leaking a daemon.
            pass


# ---------------------------------------------------------------------------
# 7. Crash/restart/recovery, review, purge and safe status
# ---------------------------------------------------------------------------


def _seed_issuing_receipt(paths: OperatorPaths, workspace: Path) -> tuple[Scope, str, str]:
    workspace.mkdir(mode=0o700, parents=True)
    os.chmod(workspace, 0o700)
    scope = ScopeStore(paths.scopes_file).load_or_create(
        profile="workspace",
        account="operator-local",
        roots=[str(workspace)],
        origins=[],
        windows=[],
        policy_rev=1,
    )
    run_id = new_uuid4()
    action_id = new_uuid4()
    intent = Intent(
        run_id=run_id,
        action_id=action_id,
        epoch=0,
        lane=Lane.TOOL,
        op=StepOp.INVOKE,
        target="workspace-draft",
        bindings={"dest": "drafts/recover.txt", "body": "secret recovery body"},
        scope_id=scope.id,
        revision=1,
        before=[],
        after=[],
        effect=Effect.DRAFT,
        deadline_ns=10_000_000_000,
    )
    journal = Journal(
        data_dir=paths.root,
        keychain=FakeKeychain(),
        allowed_roots=(str(workspace),),
        privacy_hardening=False,
    )
    try:
        receipt = journal.begin(intent, profile="workspace", policy_rev=1)
        journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)
    finally:
        journal.close()
    return scope, run_id, action_id


def test_unresolved_receipt_blocks_run_review_purge_and_status_safe(tmp_path: Path) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    paths = resolve_operator_paths(state)
    scope, run_id, action_id = _seed_issuing_receipt(paths, workspace)

    session = OperatorSession(
        paths,
        skill_name="workspace.create_draft",
        workspace=str(workspace),
        account="operator-local",
        mode="tty",
        keychain=FakeKeychain(),
        require_foreground_tty=False,
        install_sigint=False,
        control_socket=False,
        output=io.StringIO(),
    )
    outcome = asyncio.run(
        session.run(
            goal="New run must be blocked by unresolved receipt",
            slots={"dest": "drafts/new-after-crash.txt", "body": "must not be written"},
        )
    )
    assert outcome.status == "NEEDS_REVIEW"
    assert outcome.exit_code == EXIT_NEEDS_REVIEW
    assert outcome.reason == "unresolved_receipts"
    assert outcome.payload["status"] == "NEEDS_REVIEW"
    assert outcome.payload["exit_code"] == EXIT_NEEDS_REVIEW
    assert outcome.payload["outstanding_actions"] == [action_id]
    issues = cast(list[dict[str, Any]], outcome.payload["issues"])
    assert len(issues) == 1
    assert issues[0]["action_id"] == action_id
    assert issues[0]["state"] == "BLOCKED"
    assert issues[0]["reason"] == "manual_reconciliation_required"
    assert issues[0]["requires_review"] is True
    assert not (workspace / "drafts" / "new-after-crash.txt").exists()

    # The receipt moved to durable BLOCKED and was not replayed.
    journal = Journal(
        data_dir=paths.root,
        keychain=FakeKeychain(),
        allowed_roots=(str(workspace),),
        privacy_hardening=False,
    )
    try:
        receipts = journal.list_receipts(run_id)
        assert len(receipts) == 1
        assert receipts[0].id == action_id
        assert receipts[0].state == ActionState.BLOCKED
        assert journal.unresolved(scope)[0].id == action_id
    finally:
        journal.close()

    review = review_run(paths, run_id)
    assert review.exit_code == EXIT_NEEDS_REVIEW
    assert review.payload["status"] == "NEEDS_REVIEW"
    assert review.payload["exit_code"] == EXIT_NEEDS_REVIEW
    assert review.payload["outstanding_actions"] == [action_id]
    assert review.payload["receipts"][0]["id"] == action_id
    assert review.payload["receipts"][0]["state"] == "BLOCKED"
    assert "never replay" in str(review.payload["remediation"])
    assert "secret recovery body" not in json.dumps(review.payload)
    assert "drafts/recover.txt" not in json.dumps(review.payload)

    refused_payload, refused_code = purge_scope(paths, scope.id)
    assert refused_code == EXIT_NEEDS_REVIEW
    assert refused_payload["ok"] is False
    assert refused_payload["error"] == "unresolved_review_required"
    assert refused_payload["receipt_ids"] == [action_id]
    assert inspect_unresolved_receipts(paths)[0]["action_id"] == action_id
    assert review_run(paths, run_id).payload["outstanding_actions"] == [action_id]

    reviewed_payload, reviewed_code = purge_scope(paths, scope.id, review_unresolved=True)
    assert reviewed_code == EXIT_VERIFIED
    assert reviewed_payload["ok"] is True
    assert reviewed_payload["unresolved_preserved"] == 1
    assert reviewed_payload["reviewed_unresolved"] == [action_id]
    assert inspect_unresolved_receipts(paths)[0]["action_id"] == action_id

    # CLI review/purge and status/doctor agree on the same safe state.
    env = _cli_env(state, home=tmp_path / "home", path="/usr/bin:/bin")
    if sys.platform != "darwin":  # the macOS CLI refuses review and purge
        cli_review = _run_cli(["review", run_id, "--json"], env=env)
        cli_review_payload = _parse_json_stdout(cli_review)
        assert cli_review.returncode == EXIT_NEEDS_REVIEW
        assert cli_review_payload["outstanding_actions"] == [action_id]
        cli_purge = _run_cli(["purge", "--scope", scope.id, "--json"], env=env)
        assert cli_purge.returncode == EXIT_NEEDS_REVIEW
        assert _parse_json_stdout(cli_purge)["receipt_ids"] == [action_id]
        cli_purge_reviewed = _run_cli(
            ["purge", "--scope", scope.id, "--review-unresolved", "--json"], env=env
        )
        assert cli_purge_reviewed.returncode == EXIT_VERIFIED
        assert _parse_json_stdout(cli_purge_reviewed)["unresolved_preserved"] == 1

    last = read_last_status(paths)
    assert last is not None
    assert last["status"] == "NEEDS_REVIEW"
    assert last["exit_code"] == EXIT_NEEDS_REVIEW
    assert last["outstanding_actions"] == [action_id]
    assert "secret recovery body" not in json.dumps(last)
    assert "New run must be blocked" not in json.dumps(last)
    assert "new-after-crash.txt" not in json.dumps(last)
    assert stat.S_IMODE(paths.last_run_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.status_file.stat().st_mode) == 0o600

    cli_status = _run_cli(["status", "--json"], env=env)
    cli_status_payload = _parse_json_stdout(cli_status)
    assert cli_status.returncode == EXIT_VERIFIED
    assert cli_status_payload["active"] is False
    assert cli_status_payload["status"] == "NEEDS_REVIEW"
    assert cli_status_payload["outstanding_actions"] == [action_id]
    assert "secret recovery body" not in json.dumps(cli_status_payload)

    doctor = run_doctor(paths, workspace=str(workspace), live=False)
    assert doctor.exit_code == EXIT_BLOCKED
    assert doctor.payload["status"] == "blocked"
    assert doctor.payload["checks"]["journal"]["status"] == "blocked"
    assert "review" in str(doctor.payload["checks"]["journal"]["remediation"])
    assert doctor.payload["unresolved_receipts"][0]["action_id"] == action_id


def test_crashed_worker_process_receipt_recovered_without_replay(tmp_path: Path) -> None:
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    os.chmod(workspace, 0o700)
    paths = resolve_operator_paths(state)
    scope = ScopeStore(paths.scopes_file).load_or_create(
        profile="workspace",
        account="operator-local",
        roots=[str(workspace)],
        origins=[],
        windows=[],
        policy_rev=1,
    )
    run_id = new_uuid4()
    action_id = new_uuid4()
    script = (
        "import json, os, sys\n"
        "from deskagent.contracts import Intent, Lane, StepOp, Effect\n"
        "from deskagent.operator.config import resolve_operator_paths\n"
        "from deskagent.state import ActionState, FakeKeychain, Journal\n"
        f"paths = resolve_operator_paths({str(state)!r})\n"
        f"scope_id = {scope.id!r}\n"
        f"run_id = {run_id!r}\n"
        f"action_id = {action_id!r}\n"
        "intent = Intent(run_id=run_id, action_id=action_id, epoch=0, lane=Lane.TOOL, "
        "op=StepOp.INVOKE, target='workspace-draft', bindings={'dest': 'drafts/crashed.txt', "
        f"'body': 'crashed secret body'}}, scope_id=scope_id, revision=1, before=[], after=[], "
        "effect=Effect.DRAFT, deadline_ns=10_000_000_000)\n"
        "journal = Journal(data_dir=paths.root, keychain=FakeKeychain(), "
        f"allowed_roots=({str(workspace)!r},), privacy_hardening=False)\n"
        "receipt = journal.begin(intent, profile='workspace', policy_rev=1)\n"
        "journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)\n"
        "os._exit(9)\n"
    )
    env = _base_env(state_root=state, home=tmp_path / "home", path="/usr/bin:/bin")
    crashed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=20.0,
        check=False,
    )
    assert crashed.returncode == 9, (crashed.stdout, crashed.stderr)
    session = OperatorSession(
        paths,
        skill_name="workspace.create_draft",
        workspace=str(workspace),
        account="operator-local",
        mode="tty",
        keychain=FakeKeychain(),
        require_foreground_tty=False,
        install_sigint=False,
        control_socket=False,
        output=io.StringIO(),
    )
    outcome = asyncio.run(
        session.run(
            goal="Run after worker crash",
            slots={"dest": "drafts/after-crash.txt", "body": "new body"},
        )
    )
    assert outcome.status == "NEEDS_REVIEW"
    assert outcome.exit_code == EXIT_NEEDS_REVIEW
    assert outcome.payload["outstanding_actions"] == [action_id]
    assert not (workspace / "drafts" / "crashed.txt").exists()
    assert not (workspace / "drafts" / "after-crash.txt").exists()


# ---------------------------------------------------------------------------
# 8. macOS host/worker contracts executable on Linux
# ---------------------------------------------------------------------------


def test_macos_session_controller_and_shared_status_contracts() -> None:
    swift_dir = REPO_ROOT / "mac" / "DeskAgent"
    session_swift = (swift_dir / "SessionController.swift").read_text(encoding="utf-8")
    app_swift = (swift_dir / "App.swift").read_text(encoding="utf-8")
    bridge_swift = (swift_dir / "Bridge.swift").read_text(encoding="utf-8")
    approval_swift = (swift_dir / "Approval.swift").read_text(encoding="utf-8")
    keystore_swift = (swift_dir / "KeyStore.swift").read_text(encoding="utf-8")
    pbxproj = (REPO_ROOT / "mac" / "DeskAgent.xcodeproj" / "project.pbxproj").read_text(
        encoding="utf-8"
    )
    assert "SessionController.swift in Sources" in pbxproj
    assert "SessionController.swift" in pbxproj

    # Native menu integration and trusted AppKit intent dialog names.
    for title in (
        "Run Task…",
        "Store Provider Credential…",
        "Delete Provider Credential…",
        "Start Secure Session…",
        "Stop",
        "Review Current Run",
    ):
        assert title in app_swift, title
    assert "sessionController.presentRunPrompt()" in app_swift
    assert "sessionController.presentCredentialDialog()" in app_swift
    assert "sessionController.deleteCredential()" in app_swift
    assert "sessionController.noteStopFenced(reason: reason)" in app_swift
    assert "sessionController.bind(bridge: created)" in app_swift
    assert "NSSecureTextField" in session_swift
    assert "Trusted Task Input" in session_swift
    assert "No web-based approval surface" in session_swift
    assert "WKWebView" not in session_swift
    assert "WKWebView" not in app_swift
    assert "approval_cancel" in session_swift
    assert "approval_cancel" in app_swift
    assert 'invalidateApprovals(reason: "approval_cancel")' in app_swift
    assert "approvalController.invalidate(reason: reason)" in app_swift

    # Trusted intent uses only the private fd2 I frame and refuses stopped/fenced.
    assert "controlFrameIntent: UInt8 = 0x49" in session_swift
    assert "controlFrameIntent: UInt8 = 0x49" in bridge_swift
    assert "func sendTrustedIntent" in bridge_swift
    assert "guard !blocked else" in bridge_swift
    assert "let blocked = stopped || shuttingDown || fenced" in bridge_swift
    assert "writeControlFrame(type: DeskAgentHostConstants.controlFrameIntent" in bridge_swift
    assert "maxControlIntentBytes = 8192" in bridge_swift
    assert 'DESKAGENT_CONTROL_FD": "2"' in bridge_swift
    assert "sendTrustedIntent(intent)" in session_swift

    # Stop fences priority pipe and stop latch before UI/acknowledgement.
    assert "private func signalStopImmediately" in app_swift
    stop_body = app_swift[app_swift.index("private func signalStopImmediately") :]
    stop_body = stop_body[: stop_body.index("private func finishStop")]
    assert stop_body.index("signalPriorityStop(reason: reason)") < stop_body.index(
        "sessionController.noteStopFenced(reason: reason)"
    )
    assert stop_body.index("sessionController.noteStopFenced(reason: reason)") < stop_body.index(
        "DispatchQueue.main.async"
    )
    bridge_stop = bridge_swift[bridge_swift.index("func stop(reason: String") :]
    bridge_stop = bridge_stop[: bridge_stop.index("func shutdown()")]
    assert bridge_stop.index("signalPriorityStop(reason: reason)") < bridge_stop.index(
        "DispatchQueue.main.async"
    )
    assert "run_complete" in session_swift
    assert 'if stopLatchedValue && status != "CANCELLED"' in session_swift
    assert "Only a deliberate click approves" in approval_swift
    assert "Return/Enter never confirms" in approval_swift
    assert "display_sha256" in approval_swift
    assert "canonicalDisplayDigest(display) == displayDigest" in approval_swift
    assert '"display_sha256": currentDisplayDigest' in approval_swift
    assert "label.toolTip = valueText" in approval_swift
    assert 'components.host == "127.0.0.1"' in session_swift
    assert "components.port" in session_swift
    assert '["127.0.0.1", "localhost", "::1"]' not in session_swift
    assert "http://127.0.0.1:\\(port)" in session_swift
    assert "func egressPreviewLines(" in session_swift
    assert "Confirm & Send Trusted Intent" in session_swift
    assert "Confirm Before Sending" in session_swift
    assert "Cloud egress: NONE" in session_swift
    assert "named cloud provider: Anthropic Claude Haiku 5.5" in session_swift
    assert "Data potentially leaving device to the named cloud planner:" in session_swift
    assert "Slot fields/content used locally only" in session_swift
    send_body = session_swift[session_swift.index("@objc private func sendRunIntent()") :]
    send_body = send_body[: send_body.index("// MARK: - Credential dialogs")]
    assert "presentEgressPreview(" in send_body
    assert "sendTrustedIntent" not in send_body
    confirm_body = session_swift[session_swift.index("@objc private func confirmPendingIntent()") :]
    confirm_body = confirm_body[: confirm_body.index("private func promptError")]
    assert "try bridge.sendTrustedIntent(intent)" in confirm_body

    # Credential KeyStore release is a private C control frame; never logged.
    assert "writeControlFrame(type: 0x43" in bridge_swift
    assert "func releaseCredential" in keystore_swift
    assert "bridge.releaseCredential(keyId: keyId, secret: secret)" in keystore_swift
    assert 'case "request_credential"' in app_swift
    assert "keyStore.releaseCredential(keyId: keyId, bridge: active)" in app_swift
    assert "print(" not in keystore_swift
    assert "NSLog" not in keystore_swift
    assert "print(" not in session_swift
    assert "NSLog" not in session_swift

    # Shared status fixture values are present in Swift and match Python tables.
    for status, code in STATUS_FIXTURE["exit_codes"].items():
        assert f'"{status}": {code}' in session_swift
        assert exit_code_for_status(status) == code
    for status, label in STATUS_FIXTURE["labels"].items():
        assert f'"{status}": "{label}"' in session_swift
        assert TERMINAL_LABELS[status] == label
    for state in STATUS_FIXTURE["states"]:
        assert f'"{state}"' in session_swift
        assert state in TERMINAL_STATES
    assert "invalid=2 blocked=3 needs_review=4 failure=5 cancelled=130" in session_swift

    # Stable passwd-derived paths are documented/implemented for the worker.
    config_text = (SRC_DIR / "deskagent" / "operator" / "config.py").read_text(encoding="utf-8")
    worker_text = (REPO_ROOT / "packaging" / "macos" / "worker_entry.py").read_text(
        encoding="utf-8"
    )
    assert "pwd.getpwuid" in config_text
    assert "resolve_operator_paths()" in worker_text
    assert "stable" in worker_text.lower() and "passwd" in worker_text.lower()
    assert "Application Support" in (REPO_ROOT / "docs" / "privacy.md").read_text(encoding="utf-8")


def test_stable_account_paths_ignore_home_and_use_passwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd

    fake_home = tmp_path / "fake-account-home"
    fake_home.mkdir(mode=0o700)
    os.chmod(fake_home, 0o700)
    monkeypatch.setattr(
        pwd,
        "getpwuid",
        lambda _uid: SimpleNamespace(pw_dir=str(fake_home)),
    )
    monkeypatch.setattr(sys, "platform", "linux")
    with monkeypatch.context() as context:
        context.delenv("DESKAGENT_STATE_ROOT", raising=False)
        context.setenv("HOME", str(tmp_path / "ambient-home-a"))
        linux_a = resolve_operator_paths()
        context.setenv("HOME", str(tmp_path / "ambient-home-b"))
        linux_b = resolve_operator_paths()
    assert stable_account_home() == fake_home
    assert linux_a.root == fake_home / ".local" / "state" / "deskagent"
    assert linux_a.root == linux_b.root
    assert linux_a.home == linux_b.home == fake_home
    assert not (tmp_path / "ambient-home-a").exists()
    assert not (tmp_path / "ambient-home-b").exists()

    monkeypatch.setattr(sys, "platform", "darwin")
    with monkeypatch.context() as context:
        context.delenv("DESKAGENT_STATE_ROOT", raising=False)
        context.setenv("HOME", str(tmp_path / "ambient-home-c"))
        darwin_a = resolve_operator_paths()
        context.setenv("HOME", str(tmp_path / "ambient-home-d"))
        darwin_b = resolve_operator_paths()
    expected_darwin = fake_home / "Library" / "Application Support" / "DeskAgent"
    assert darwin_a.root == expected_darwin
    assert darwin_a.root == darwin_b.root
    assert darwin_a.journal_dir == expected_darwin
    assert darwin_a.knowledge_root == expected_darwin / "knowledge"
    assert darwin_a.runs_dir == expected_darwin / "run" / "runs"
    assert darwin_a.lock_path == expected_darwin / "session.lock"
    assert not (tmp_path / "ambient-home-c").exists()


def test_host_bridge_keychain_reads_private_credential_frame_without_logging(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "sk-test-not-a-real-secret-1234567890"

    class FakeBridge:
        def __init__(self, payload: bytes | None, *, ok: bool = True) -> None:
            self.payload = payload
            self.ok = ok
            self.calls: list[tuple[str, dict[str, Any]]] = []

        def call(
            self, kind: str, body: Mapping[str, Any], *, timeout_s: float = 2.0
        ) -> Mapping[str, Any]:
            del timeout_s
            self.calls.append((kind, dict(body)))
            return {"ok": self.ok}

        def read_control_credential(self, *, timeout_s: float = 2.0) -> bytes | None:
            del timeout_s
            return self.payload

    payload = json.dumps({"key_id": PROVIDER_API_KEY_ID, "value": secret}).encode("utf-8")
    bridge = FakeBridge(payload)
    keychain = HostBridgeKeychain(bridge)
    assert keychain.get(PROVIDER_API_KEY_ID) == secret.encode("utf-8")
    assert bridge.calls == [("request_credential", {"key_id": PROVIDER_API_KEY_ID})]
    captured = capsys.readouterr()
    assert secret not in captured.out
    assert secret not in captured.err
    assert secret not in repr(keychain)
    with pytest.raises(KeychainError):
        keychain.set(PROVIDER_API_KEY_ID, b"new-secret")
    # Unknown key IDs do not request a credential frame.
    assert keychain.get("other.key") is None
    assert len(bridge.calls) == 1

    for bad_payload in (
        None,
        b"",
        b"{bad",
        json.dumps({"key_id": "other", "value": secret}).encode(),
        json.dumps({"key_id": PROVIDER_API_KEY_ID, "value": ""}).encode(),
        json.dumps({"key_id": PROVIDER_API_KEY_ID, "value": secret, "extra": 1}).encode(),
        b"x" * 9000,
    ):
        assert HostBridgeKeychain(FakeBridge(bad_payload)).get(PROVIDER_API_KEY_ID) is None
    assert HostBridgeKeychain(FakeBridge(payload, ok=False)).get(PROVIDER_API_KEY_ID) is None


def _control_frame(frame_type: bytes, payload: bytes) -> bytes:
    return frame_type + len(payload).to_bytes(4, "big") + payload


def _json_line(message: Mapping[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n"


def _worker_env(home: Path, state_root: Path, workspace: Path) -> dict[str, str]:
    del workspace
    return {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(SRC_DIR),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DESKAGENT_HOST_IN_FD": "0",
        "DESKAGENT_HOST_OUT_FD": "1",
        "DESKAGENT_CONTROL_FD": "2",
        "DESKAGENT_STATE_ROOT": str(state_root),
    }


def _spawn_worker_entry(
    home: Path, state_root: Path, workspace: Path
) -> tuple[subprocess.Popen[bytes], int, int, int]:
    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()
    control_r, control_w = os.pipe()
    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "packaging" / "macos" / "worker_entry.py")],
        stdin=stdin_r,
        stdout=stdout_w,
        stderr=control_r,
        env=_worker_env(home, state_root, workspace),
        close_fds=True,
    )
    os.close(stdin_r)
    os.close(stdout_w)
    os.close(control_r)
    return proc, stdin_w, stdout_r, control_w


_WORKER_READ_BUFFERS: dict[int, bytearray] = {}


def _read_worker_line(fd: int, timeout: float = 2.0) -> dict[str, Any] | None:
    """Read one NDJSON frame, preserving partial bytes across timeouts.

    Worker stdout is a byte stream: a frame may be fragmented across read
    timeouts and several complete lines may arrive in one read.  Buffer per fd
    so a timed-out poll never discards the prefix and the next call resumes at
    the next complete line rather than parsing a suffix.
    """
    buf = _WORKER_READ_BUFFERS.setdefault(fd, bytearray())
    deadline = time.monotonic() + timeout
    while True:
        newline = buf.find(b"\n")
        if newline >= 0:
            line = bytes(buf[:newline])
            del buf[: newline + 1]
            parsed = json.loads(line.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
        if not ready:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            _WORKER_READ_BUFFERS.pop(fd, None)
            return None
        buf.extend(chunk)


def test_read_worker_line_preserves_fragmented_frames_and_multiple_lines() -> None:
    read_fd, write_fd = os.pipe()
    try:
        frame = _json_line({"v": 1, "id": "frag-1", "kind": "event", "body": {"value": "—"}})
        split = len(frame) // 2
        os.write(write_fd, frame[:split])
        # Several poll windows time out without discarding the partial frame.
        for _ in range(3):
            assert _read_worker_line(read_fd, timeout=0.04) is None
        os.write(write_fd, frame[split:])
        parsed = _read_worker_line(read_fd, timeout=0.5)
        assert parsed is not None
        assert parsed["id"] == "frag-1" and parsed["body"]["value"] == "—"

        first = _json_line({"v": 1, "id": "multi-1", "kind": "event", "body": {"n": 1}})
        second = _json_line({"v": 1, "id": "multi-2", "kind": "event", "body": {"n": 2}})
        os.write(write_fd, first + second[:5])
        got_first = _read_worker_line(read_fd, timeout=0.5)
        assert got_first is not None and got_first["id"] == "multi-1"
        # The buffered prefix of the second line survives the timeout.
        assert _read_worker_line(read_fd, timeout=0.04) is None
        os.write(write_fd, second[5:])
        got_second = _read_worker_line(read_fd, timeout=0.5)
        assert got_second is not None and got_second["id"] == "multi-2"
    finally:
        _WORKER_READ_BUFFERS.pop(read_fd, None)
        for fd in (read_fd, write_fd):
            with contextlib.suppress(OSError):
                os.close(fd)


def test_mac_host_bridge_serializes_concurrent_line_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    bridge = MacHostBridge(read_fd=in_r, write_fd=out_w, read_nonce=False)
    real_write = os.write
    write_calls: list[int] = []
    calls_lock = threading.Lock()

    def trickle(fd: int, data: Any) -> int:
        if fd != out_w:
            return real_write(fd, data)
        with calls_lock:
            write_calls.append(fd)
        time.sleep(0.001)
        return real_write(fd, bytes(data[:1]))

    monkeypatch.setattr(os, "write", trickle)
    line_a = b"A" * 60 + b"\n"
    line_b = b"B" * 60 + b"\n"
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def writer(line: bytes) -> None:
        try:
            barrier.wait(timeout=2.0)
            bridge._send_line(line)
        except BaseException as exc:  # pragma: no cover - assertion reports
            errors.append(exc)

    threads = [
        threading.Thread(target=writer, args=(line_a,), daemon=True),
        threading.Thread(target=writer, args=(line_b,), daemon=True),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)
    assert not errors, errors
    assert all(not thread.is_alive() for thread in threads)
    assert len(write_calls) >= 2
    bridge.close()
    with contextlib.suppress(OSError):
        os.close(in_w)
    output = bytearray()
    while True:
        chunk = os.read(out_r, 4096)
        if not chunk:
            break
        output.extend(chunk)
    with contextlib.suppress(OSError):
        os.close(out_r)
    assert bytes(output) in (line_a + line_b, line_b + line_a), bytes(output)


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
    _WORKER_READ_BUFFERS.pop(stdout_r, None)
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


def test_worker_entry_private_pipe_runs_trusted_intent_and_priority_stop(
    short_tmp_path: Path,
) -> None:
    home = short_tmp_path / "worker-home"
    home.mkdir(mode=0o700)
    state = short_tmp_path / "state"
    workspace = short_tmp_path / "workspace"
    proc, stdin_w, stdout_r, control_w = _spawn_worker_entry(home, state, workspace)
    try:
        nonce = b"W" * 32
        os.write(control_w, _control_frame(b"N", nonce))
        hello = _read_worker_line(stdout_r)
        assert hello is not None and hello["kind"] == "hello"
        assert hello["body"]["nonce_sha256"] == hashlib.sha256(nonce).hexdigest()
        os.write(stdin_w, _hello_response(nonce))

        intent = {
            "v": 1,
            "profile": "workspace",
            "goal": "Create a worker draft",
            "slots": {"dest": "drafts/worker.txt", "body": "worker body"},
            "account": "operator-local",
            "workspace": str(workspace),
            "headless": False,
            "skill": "workspace.create_draft",
        }
        os.write(
            control_w,
            _control_frame(b"I", json.dumps(intent, separators=(",", ":")).encode("utf-8")),
        )
        events: list[dict[str, Any]] = []
        deadline = time.monotonic() + 15.0
        seq = 0
        run_event: dict[str, Any] | None = None
        while time.monotonic() < deadline and run_event is None:
            seq += 1
            os.write(
                stdin_w,
                _json_line(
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
                ),
            )
            line = _read_worker_line(stdout_r, timeout=0.1)
            if line is None:
                if proc.poll() is not None:
                    break
                continue
            events.append(line)
            body = line.get("body")
            if (
                line.get("kind") == "event"
                and isinstance(body, dict)
                and body.get("type") == "run_complete"
            ):
                run_event = body
        assert run_event is not None, events
        assert run_event["status"] == "VERIFIED"
        assert run_event["exit_code"] == 0
        assert run_event["reason"] == "task_verified"
        assert run_event["completed_checks"] == [
            "workspace_reader.content",
            "workspace_reader.exists",
        ]
        assert run_event["outstanding_actions"] == []
        assert (workspace / "drafts" / "worker.txt").read_bytes() == b"worker body"
        assert stat.S_IMODE(state.stat().st_mode) == 0o700

        os.write(control_w, _control_frame(b"S", b"stop"))
        ack: dict[str, Any] | None = None
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            line = _read_worker_line(stdout_r, timeout=0.2)
            if line is None:
                if proc.poll() is not None:
                    break
                continue
            events.append(line)
            body = line.get("body")
            if (
                line.get("kind") == "event"
                and isinstance(body, dict)
                and body.get("type") == "priority_stop_ack"
            ):
                ack = body
                break
        assert ack is not None, events
        assert ack["reason"] == "stop"
        assert proc.wait(timeout=2.0) == 0
    finally:
        _stop_worker(proc, stdin_w, stdout_r, control_w)


class _FakeWorkerBridge:
    """Deterministic in-process stand-in for the strict native host bridge."""

    control_fd = 2
    priority_fd = None

    def __init__(self, *, block_ack: bool = False) -> None:
        self.handlers: dict[str, list[Callable[[Any], None]]] = {}
        self._intents: queue.Queue[bytes] = queue.Queue()
        self._stop_event = threading.Event()
        self._stop_reason = "stop"
        self._alive = True
        self._lock = threading.Lock()
        self.started = threading.Event()
        self.closed = threading.Event()
        self.ack_started = threading.Event()
        self.ack_block = threading.Event()
        if not block_ack:
            self.ack_block.set()
        self.notifications: list[tuple[str, dict[str, Any]]] = []

    @property
    def alive(self) -> bool:
        return self._alive

    def on_notification(self, kind: str, callback: Callable[[Any], None]) -> None:
        self.handlers.setdefault(kind, []).append(callback)

    def start(self) -> _FakeWorkerBridge:
        self.started.set()
        return self

    def wait_priority_stop(self, timeout_s: float) -> str | None:
        if self._stop_event.wait(timeout_s):
            return self._stop_reason
        return None

    def read_control_intent(self, timeout_s: float) -> bytes | None:
        try:
            return self._intents.get(timeout=timeout_s)
        except queue.Empty:
            return None

    def enqueue_intent(self, payload: bytes) -> None:
        self._intents.put(payload)

    def request_stop(self, reason: str = "escape") -> None:
        self._stop_reason = reason
        self._stop_event.set()

    def heartbeat(self) -> None:
        for callback in list(self.handlers.get("heartbeat", [])):
            callback(SimpleNamespace(kind="heartbeat", body={}))

    def notify(self, kind: str, body: Mapping[str, Any]) -> None:
        copied = dict(body)
        with self._lock:
            self.notifications.append((kind, copied))
        if copied.get("type") == "priority_stop_ack":
            self.ack_started.set()
            self.ack_block.wait(5.0)

    def close(self) -> None:
        self._alive = False
        self.closed.set()


class _FakeOperatorSession:
    def __init__(self, factory: _FakeSessionFactory, *_args: Any, **_kwargs: Any) -> None:
        self._factory = factory
        self.stop_calls: list[str] = []
        self.stop_event = threading.Event()
        if factory.pause_init:
            factory.init_entered.set()
            if not factory.init_gate.wait(5.0):
                raise RuntimeError("test did not release init gate")

    async def run(self, *, goal: str, slots: Mapping[str, str]) -> Any:
        del goal, slots
        self._factory.run_called.set()
        self._factory.run_started.set()
        while not self.stop_event.is_set():
            await asyncio.sleep(0.005)
        return SimpleNamespace(
            status="CANCELLED",
            exit_code=130,
            reason="stop_latched",
            run_id="run-cancelled",
            profile="workspace",
            scope_id="scope-cancelled",
            payload={
                "state": "stopped",
                "verdicts": [],
                "outstanding_actions": [],
                "estimated_cost_micro_usd": 0,
                "confirmed_cost_micro_usd": 0,
            },
        )

    def stop(self, reason: str) -> None:
        self.stop_calls.append(reason)
        self._factory.stop_called.set()
        self.stop_event.set()


class _FakeSessionFactory:
    def __init__(self, *, pause_init: bool = False) -> None:
        self.pause_init = pause_init
        self.init_gate = threading.Event()
        if not pause_init:
            self.init_gate.set()
        self.init_entered = threading.Event()
        self.run_called = threading.Event()
        self.run_started = threading.Event()
        self.stop_called = threading.Event()
        self.instances: list[_FakeOperatorSession] = []

    def __call__(self, *_args: Any, **_kwargs: Any) -> _FakeOperatorSession:
        session = _FakeOperatorSession(self, *_args, **_kwargs)
        self.instances.append(session)
        return session


def _load_worker_entry_module() -> Any:
    name = "ticket12_worker_entry_under_test"
    spec = importlib.util.spec_from_file_location(
        name, REPO_ROOT / "packaging" / "macos" / "worker_entry.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _start_worker_harness(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    block_ack: bool = False,
    pause_init: bool = False,
) -> dict[str, Any]:
    worker_module = _load_worker_entry_module()
    bridge = _FakeWorkerBridge(block_ack=block_ack)
    probe = SimpleNamespace(close=lambda: None)
    factory = _FakeSessionFactory(pause_init=pause_init)
    monkeypatch.setattr(worker_module, "_prepare_control_stdio", lambda: None)
    monkeypatch.setattr(
        worker_module,
        "MacHostBridge",
        SimpleNamespace(from_inherited=lambda: bridge),
    )
    monkeypatch.setattr(worker_module, "MacOSProbe", lambda bridge: probe)
    monkeypatch.setattr(operator_session, "OperatorSession", factory)
    workspace = tmp_path / "worker-ws"
    workspace.mkdir(mode=0o700)
    intent = {
        "v": 1,
        "profile": "workspace",
        "goal": "Deterministic worker race regression",
        "slots": {"dest": "drafts/race.txt", "body": "race body"},
        "account": "operator-local",
        "workspace": str(workspace),
        "skill": "workspace.create_draft",
    }
    payload = json.dumps(intent, sort_keys=True).encode("utf-8")
    result: dict[str, Any] = {}

    def run_main() -> None:
        result["rc"] = worker_module.main()

    thread = threading.Thread(target=run_main, name="ticket12-worker-main", daemon=True)
    thread.start()
    assert bridge.started.wait(2.0)
    heartbeat_stop = threading.Event()

    def heartbeat_loop() -> None:
        while not heartbeat_stop.wait(0.05):
            bridge.heartbeat()

    heartbeat_thread = threading.Thread(target=heartbeat_loop, daemon=True)
    heartbeat_thread.start()
    return {
        "module": worker_module,
        "bridge": bridge,
        "factory": factory,
        "workspace": workspace,
        "payload": payload,
        "thread": thread,
        "result": result,
        "heartbeat_stop": heartbeat_stop,
        "heartbeat_thread": heartbeat_thread,
    }


def _finish_worker_harness(harness: dict[str, Any]) -> None:
    harness["heartbeat_stop"].set()
    harness["heartbeat_thread"].join(timeout=1.0)
    harness["thread"].join(timeout=3.0)
    assert not harness["thread"].is_alive(), "worker main thread did not exit"
    assert harness["result"].get("rc") == 0


def test_worker_entry_stop_during_setup_latches_before_ack_and_rejects_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _start_worker_harness(monkeypatch, tmp_path, pause_init=True, block_ack=True)
    bridge: _FakeWorkerBridge = harness["bridge"]
    factory: _FakeSessionFactory = harness["factory"]
    try:
        bridge.enqueue_intent(harness["payload"])
        assert factory.init_entered.wait(2.0), "intent did not reach paused setup"
        assert not factory.run_called.is_set()
        # Stop arrives while the session object exists but is not yet published,
        # and the priority ACK notification is blocked in flight.
        bridge.request_stop("escape")
        assert bridge.ack_started.wait(2.0), "priority stop ACK was not attempted"
        assert not bridge.ack_block.is_set()
        # Release setup while ACK is still blocked: publication must be
        # rejected after the fence, so no run may start even though the host
        # has not yet completed the ACK notification.
        factory.init_gate.set()
        assert not factory.run_called.wait(0.2)
        assert not bridge.closed.is_set()
        bridge.ack_block.set()
        _finish_worker_harness(harness)
        assert not factory.run_called.is_set()
        assert len(factory.instances) == 1
        assert factory.instances[0].stop_calls == []
        assert not (harness["workspace"] / "drafts" / "race.txt").exists()
        types = [body.get("type") for _kind, body in bridge.notifications]
        assert types.count("priority_stop_ack") == 1
        assert "run_complete" not in types
    finally:
        factory.init_gate.set()
        bridge.ack_block.set()
        harness["heartbeat_stop"].set()
        if harness["thread"].is_alive():
            harness["heartbeat_thread"].join(timeout=1.0)


def test_worker_entry_trips_published_session_before_blocking_priority_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = _start_worker_harness(monkeypatch, tmp_path, block_ack=True)
    bridge: _FakeWorkerBridge = harness["bridge"]
    factory: _FakeSessionFactory = harness["factory"]
    try:
        assert not bridge.ack_block.is_set()
        bridge.enqueue_intent(harness["payload"])
        assert factory.run_started.wait(2.0), "worker did not publish and start the session"
        bridge.request_stop("escape")
        assert bridge.ack_started.wait(2.0), "priority stop notification was not attempted"
        # Notification is still blocked inside ACK; the published session must
        # already have been tripped synchronously before that notification.
        assert factory.stop_called.is_set()
        assert len(factory.instances) == 1
        assert factory.instances[0].stop_calls == ["escape"]
        assert not bridge.closed.is_set()
        bridge.ack_block.set()
        _finish_worker_harness(harness)
        assert factory.instances[0].stop_calls == ["escape"]
        types = [body.get("type") for _kind, body in bridge.notifications]
        assert types.count("priority_stop_ack") == 1
        assert not (harness["workspace"] / "drafts" / "race.txt").exists()
    finally:
        bridge.ack_block.set()
        harness["heartbeat_stop"].set()
        if harness["thread"].is_alive():
            harness["heartbeat_thread"].join(timeout=1.0)


def test_worker_entry_bad_handshake_and_closed_control_fail_closed(tmp_path: Path) -> None:
    home = tmp_path / "worker-home"
    home.mkdir(mode=0o700)
    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    proc, stdin_w, stdout_r, control_w = _spawn_worker_entry(home, state, workspace)
    try:
        nonce = b"B" * 32
        os.write(control_w, _control_frame(b"N", nonce))
        hello = _read_worker_line(stdout_r)
        assert hello is not None and hello["kind"] == "hello"
        os.write(stdin_w, _hello_response(nonce, wrong=True))
        assert proc.wait(timeout=2.5) == 2
    finally:
        _stop_worker(proc, stdin_w, stdout_r, control_w)

    proc, stdin_w, stdout_r, control_w = _spawn_worker_entry(home, state, workspace)
    try:
        # Closing the private control descriptor without a nonce fails closed.
        os.close(control_w)
        control_w = -1
        assert proc.wait(timeout=2.5) == 2
    finally:
        if control_w >= 0:
            _stop_worker(proc, stdin_w, stdout_r, control_w)
        else:
            for fd in (stdin_w, stdout_r):
                with contextlib.suppress(OSError):
                    os.close(fd)


# ---------------------------------------------------------------------------
# 9. Packaging, docs and offline installed-wheel smoke
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def test_linux_packaging_scripts_and_artifacts_manifest(tmp_path: Path) -> None:
    scripts = [
        REPO_ROOT / "packaging" / "linux" / "build_package.sh",
        REPO_ROOT / "packaging" / "linux" / "provision_chromium.sh",
        REPO_ROOT / "packaging" / "linux" / "install.sh",
    ]
    for script in scripts:
        assert script.is_file()
        assert script.stat().st_mode & 0o111
        syntax = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert syntax.returncode == 0, (script, syntax.stderr)
        text = script.read_text(encoding="utf-8")
        assert text.startswith("#!/usr/bin/env bash")
        assert "set -euo pipefail" in text
    build_text = scripts[0].read_text(encoding="utf-8")
    for needle in (
        "uv build --wheel",
        "tests/fixtures/build-constraints.txt",
        "--hash=sha256:",
        "--no-header",
        "manifest.json",
        "SHA256SUMS",
        "chromium",
        "1260",
        "deskagent = deskagent.cli:main",
    ):
        assert needle in build_text, needle
    assert "x11" in build_text.lower() or "X11" in build_text
    provision_text = scripts[1].read_text(encoding="utf-8")
    assert "--check" in provision_text and "--provision" in provision_text
    assert "1.66.1" in provision_text and "1260" in provision_text
    assert "playwright install chromium" in provision_text
    install_text = scripts[2].read_text(encoding="utf-8")
    assert "--require-hashes" in install_text
    assert "--no-deps --offline" in install_text
    assert "BLOCKED:" in install_text and "exit 2" in install_text

    dist_dir = REPO_ROOT / "dist" / "linux"
    manifest_path = dist_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert manifest["v"] == 1
        assert manifest["package"] == "deskagent"
        assert manifest["version"] == "0.1.0"
        assert manifest["platform"] == "linux-x86_64"
        assert manifest["python"] == "3.12"
        assert manifest["entry_point"] == "deskagent = deskagent.cli:main"
        assert manifest["chromium"]["playwright_version"] == "1.66.1"
        assert manifest["chromium"]["revision"] == "1260"
        assert manifest["requirements"]["hash_locked"] is True
        wheel = dist_dir / manifest["wheel"]["file"]
        requirements = dist_dir / manifest["requirements"]["file"]
        assert wheel.is_file() and wheel.name.startswith("deskagent-")
        assert requirements.is_file()
        assert _sha256(wheel) == manifest["wheel"]["sha256"]
        assert _sha256(requirements) == manifest["requirements"]["sha256"]
        req_text = requirements.read_text(encoding="utf-8")
        assert "--hash=sha256:" in req_text
        assert "deskagent==" not in req_text
        assert not req_text.startswith("#")
        assert "This file was autogenerated" not in req_text
        for leaked in ("/home/", "/Users/", "/tmp/opencode", str(REPO_ROOT), "file://"):
            assert leaked not in req_text, leaked
            assert leaked not in json.dumps(manifest, ensure_ascii=False), leaked
        sums = (dist_dir / "SHA256SUMS").read_text(encoding="utf-8")
        assert manifest["wheel"]["sha256"] in sums
        assert manifest["requirements"]["sha256"] in sums
        for leaked in ("/home/", "/Users/", "/tmp/opencode", str(REPO_ROOT), "file://"):
            assert leaked not in sums, leaked
        assert len(sums.splitlines()) == 4
        for name in manifest["scripts"]:
            artifact = dist_dir / name
            assert artifact.is_file() and artifact.stat().st_mode & 0o111
            digest = _sha256(artifact)
            assert digest == _sha256(REPO_ROOT / "packaging" / "linux" / name)
            assert manifest["script_sha256"][name] == digest
            assert f"{digest}  {name}" in sums

    # No local absolute paths in the ticket 12 source/docs/packaging files.
    new_paths = [
        REPO_ROOT / "src" / "deskagent" / "cli.py",
        *sorted((REPO_ROOT / "src" / "deskagent" / "operator").glob("*.py")),
        *sorted((REPO_ROOT / "packaging" / "linux").glob("*.sh")),
        REPO_ROOT / "packaging" / "macos" / "worker_entry.py",
        REPO_ROOT / "mac" / "DeskAgent" / "SessionController.swift",
        REPO_ROOT / "docs" / "linux.md",
        REPO_ROOT / "docs" / "privacy.md",
        REPO_ROOT / "docs" / "macos.md",
        *sorted((REPO_ROOT / "examples").glob("*.json")),
        FIXTURE_PATH,
    ]
    for path in new_paths:
        text = path.read_text(encoding="utf-8")
        for needle in ("/home/", "/Users/", "/tmp/opencode", str(REPO_ROOT)):
            assert needle not in text, (path, needle)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
def test_linux_build_package_preserves_unrelated_files_and_refuses_unsafe_targets(
    tmp_path: Path,
) -> None:
    script = REPO_ROOT / "packaging" / "linux" / "build_package.sh"

    # An existing target may contain unrelated sentinels (including an old
    # wheel name and a stale generated file); only named outputs are replaced.
    target = tmp_path / "custom-package"
    target.mkdir(mode=0o700)
    sentinel = target / "unrelated-sentinel.txt"
    sentinel.write_text("must survive\n", encoding="utf-8")
    nested = target / "unrelated-dir" / "nested-sentinel.txt"
    nested.parent.mkdir(mode=0o700)
    nested.write_text("nested must survive\n", encoding="utf-8")
    old_wheel = target / "deskagent-0.0.0-py3-none-any.whl"
    old_wheel.write_bytes(b"old unrelated wheel bytes")
    stale_manifest = target / "manifest.json"
    stale_manifest.write_text("stale manifest\n", encoding="utf-8")

    env = _base_env(extra={"DESKAGENT_LINUX_PACKAGE_DIR": str(target)})
    built = subprocess.run(
        ["bash", str(script)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180.0,
        check=False,
    )
    assert built.returncode == 0, (built.stdout, built.stderr)
    assert sentinel.read_text(encoding="utf-8") == "must survive\n"
    assert nested.read_text(encoding="utf-8") == "nested must survive\n"
    assert old_wheel.read_bytes() == b"old unrelated wheel bytes"
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["package"] == "deskagent"
    wheel = target / manifest["wheel"]["file"]
    assert wheel.is_file()
    assert _sha256(wheel) == manifest["wheel"]["sha256"]
    assert wheel.name != old_wheel.name
    assert _sha256(target / "requirements.txt") == manifest["requirements"]["sha256"]
    sums = (target / "SHA256SUMS").read_text(encoding="utf-8")
    assert len(sums.splitlines()) == 4
    for name in ("provision_chromium.sh", "install.sh"):
        assert (target / name).stat().st_mode & 0o111
        assert f"{_sha256(target / name)}  {name}" in sums

    # A symlink destination is refused before any build/write; the symlink
    # target and its unrelated sentinel remain untouched.
    real_target = tmp_path / "real-target"
    real_target.mkdir(mode=0o700)
    real_sentinel = real_target / "symlink-victim.txt"
    real_sentinel.write_text("symlink victim\n", encoding="utf-8")
    link_target = tmp_path / "link-target"
    link_target.symlink_to(real_target, target_is_directory=True)
    link_env = _base_env(extra={"DESKAGENT_LINUX_PACKAGE_DIR": str(link_target)})
    refused_link = subprocess.run(
        ["bash", str(script)],
        cwd=str(REPO_ROOT),
        env=link_env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert refused_link.returncode == 2
    assert "BLOCKED:" in refused_link.stderr and "symlink" in refused_link.stderr.lower()
    assert real_sentinel.read_text(encoding="utf-8") == "symlink victim\n"
    assert not (real_target / "manifest.json").exists()
    assert not (real_target / "SHA256SUMS").exists()

    # Relative, root and traversal-like destinations fail closed before build.
    for unsafe in ("relative/package-out", "/", str(tmp_path / "a" / ".." / "b")):
        unsafe_env = _base_env(extra={"DESKAGENT_LINUX_PACKAGE_DIR": unsafe})
        refused = subprocess.run(
            ["bash", str(script)],
            cwd=str(REPO_ROOT),
            env=unsafe_env,
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        assert refused.returncode == 2, (unsafe, refused.stdout, refused.stderr)
        assert "BLOCKED:" in refused.stderr

    build_text = script.read_text(encoding="utf-8")
    assert 'rm -rf "$out_dir"' not in build_text
    assert "--clear" not in build_text
    assert "mktemp -d" in build_text
    assert "publish.$$" in build_text


def test_installed_wheel_smoke_offline_with_operator_resources(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    site_dir = tmp_path / "site"
    build = subprocess.run(
        [
            "uv",
            "build",
            "--wheel",
            "--clear",
            "--out-dir",
            str(dist_dir),
            "--build-constraints",
            str(REPO_ROOT / "tests" / "fixtures" / "build-constraints.txt"),
            str(REPO_ROOT),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120.0,
        check=False,
    )
    assert build.returncode == 0, (build.stdout, build.stderr)
    wheels = sorted(dist_dir.glob("deskagent-*.whl"))
    assert len(wheels) == 1
    install = subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            sys.executable,
            "--target",
            str(site_dir),
            "--no-deps",
            "--offline",
            "--link-mode=copy",
            str(wheels[0]),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    assert install.returncode == 0, (install.stdout, install.stderr)
    entry_points = (site_dir / "deskagent-0.1.0.dist-info" / "entry_points.txt").read_text(
        encoding="utf-8"
    )
    assert "deskagent = deskagent.cli:main" in entry_points
    for example in ("orders.json", "workspace.json"):
        assert (site_dir / "deskagent" / "_resources" / "examples" / example).is_file()
    env = _base_env(home=tmp_path / "home", path="/usr/bin:/bin")
    env["PYTHONPATH"] = str(site_dir)
    script = (
        "import json, pathlib, sys\n"
        "import deskagent.cli as cli\n"
        "import deskagent.operator.config as config\n"
        "site = pathlib.Path(sys.argv[1]).resolve()\n"
        "repo = pathlib.Path(sys.argv[2]).resolve()\n"
        "module = pathlib.Path(cli.__file__).resolve()\n"
        "assert module.is_relative_to(site), module\n"
        "assert not module.is_relative_to(repo), module\n"
        "assert callable(cli.main)\n"
        "assert 'playwright' not in sys.modules\n"
        "assert config.PROFILE_NAMES == ('orders', 'workspace')\n"
        "print(json.dumps({'cli': str(module)}))\n"
    )
    imported = subprocess.run(
        [sys.executable, "-c", script, str(site_dir), str(REPO_ROOT)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert imported.returncode == 0, (imported.stdout, imported.stderr)
    smoke_env = dict(env)
    smoke_env["PYTHONPATH"] = str(site_dir)
    smoke = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tests" / "integration" / "wheel_smoke.py"),
            str(site_dir),
            str(REPO_ROOT),
        ],
        cwd=str(tmp_path),
        env=smoke_env,
        capture_output=True,
        text=True,
        timeout=60.0,
        check=False,
    )
    assert smoke.returncode == 0, (smoke.stdout, smoke.stderr)
    smoke_payload = json.loads(smoke.stdout.strip().splitlines()[-1])
    assert smoke_payload["credentials_used"] is False
    assert set(smoke_payload["operator_examples"]) == {"orders.json", "workspace.json"}
    assert Path(smoke_payload["operator_cli"]).is_relative_to(site_dir.resolve())


def test_mac_packaging_blocked_without_prerequisites_and_docs_cover_required_topics() -> None:
    env = _base_env(home=REPO_ROOT, path=os.environ.get("PATH", "/usr/bin:/bin"))
    result = subprocess.run(
        ["bash", str(REPO_ROOT / "packaging" / "macos" / "build_app.sh")],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert result.returncode == 2
    assert "BLOCKED:" in result.stderr
    assert "Traceback" not in result.stderr
    if sys.platform != "darwin":
        assert "macOS" in result.stderr
    makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "mac-package:" in makefile and "packaging/macos/build_app.sh" in makefile
    assert "linux-package:" in makefile and "packaging/linux/build_package.sh" in makefile
    assert "operator-test:" in makefile and "tests/integration/test_operator.py" in makefile

    def doc_contains(text: str, needle: str) -> bool:
        return " ".join(needle.lower().split()) in " ".join(text.lower().split())

    linux_doc = (REPO_ROOT / "docs" / "linux.md").read_text(encoding="utf-8")
    for needle in (
        "make linux-package",
        "make operator-test",
        "doctor",
        "foreground TTY",
        "control.sock",
        "0600",
        "0700",
        "exit code",
        "Chromium",
        "1260",
        "X11",
        "Rotate credentials",
        "Restricting apps",
        "Full local state deletion",
        "no provider key",
    ):
        assert doc_contains(linux_doc, needle), needle
    privacy_doc = (REPO_ROOT / "docs" / "privacy.md").read_text(encoding="utf-8")
    for needle in (
        "pwd.getpwuid",
        "0700",
        "0600",
        "Delete local state",
        "Rotate credentials",
        "Restrict apps",
        "local.deskagent.host",
        "deskagent.anthropic.api_key.v1",
        "web page",
        "local skills",
        "configured provider credential",
    ):
        assert doc_contains(privacy_doc, needle), needle
    macos_doc = (REPO_ROOT / "docs" / "macos.md").read_text(encoding="utf-8")
    for needle in (
        "Ticket 12 operator integration",
        "SessionController.swift",
        "Run Task…",
        "Store Provider Credential…",
        "Delete Provider Credential…",
        "I` frame",
        "approval_cancel",
        "pwd.getpwuid",
        "HostBridgeKeychain",
        "BLOCKED/NOT RUN",
    ):
        assert doc_contains(macos_doc, needle), needle
    recovery_doc = (REPO_ROOT / "docs" / "recovery.md").read_text(encoding="utf-8")
    assert doc_contains(recovery_doc, "Operator integration notes for ticket 12")
    assert doc_contains(recovery_doc, "never replayed") or doc_contains(
        recovery_doc, "never replays"
    )


# ---------------------------------------------------------------------------
# 10. Sanitization, status rendering, scope persistence and import side effects
# ---------------------------------------------------------------------------


def test_report_and_status_rendering_escape_controls_and_preserve_safe_fields(
    tmp_path: Path,
) -> None:
    malicious = "bad\x1b[31m\u202e\x07 reason"
    report: dict[str, Any] = {
        "status": "NEEDS_REVIEW",
        "reason": malicious,
        "run_id": "run-\x1b[31m\u202e-1",
        "verdicts": [
            {"state": "pass", "check_id": "workspace_reader.content"},
            {"state": "fail", "check_id": "workspace_reader.exists"},
        ],
        "outstanding_actions": ["action:0000000000000001"],
        "estimated_cost_micro_usd": 12,
        "confirmed_cost_micro_usd": 10,
        "cost_micro_usd": 22,
        "goal": "RAW GOAL SECRET 123",
        "slots": {"body": "RAW SLOT SECRET 456"},
        "clarification": "secret sk-test-123456789 \u202e",
        "profile": "workspace",
    }
    lines = render_report_lines(
        report,
        profile="workspace",
        scope_id="scope-safe",
        issues=[
            {
                "action_id": "action:0000000000000001",
                "state": "BLOCKED",
                "reason": "manual_reconciliation_required",
                "run_id": "run-1",
            }
        ],
    )
    text = "\n".join(lines)
    assert "result: needs review (NEEDS_REVIEW)" in text
    assert "completed checks: workspace_reader.content" in text
    assert "pending uncertain effects: action:0000000000000001" in text
    assert "cost estimated: $0.000012 (12 micro-USD)" in text
    assert "cost actual: $0.000010 (10 micro-USD)" in text
    assert "cost total: $0.000022 (22 micro-USD)" in text
    assert "exit code: 4" in text
    assert "review required:" in text
    assert "deskagent review run-1" in text
    assert "\x1b" not in text
    assert "\u202e" not in text
    assert "\x07" not in text
    assert "\\x1b" in text
    assert "\\u202e" in text
    assert "RAW GOAL SECRET" not in text
    assert "RAW SLOT SECRET" not in text
    assert "sk-test-123456789" not in text

    status_payload = {
        "v": 1,
        "status": "NEEDS_REVIEW",
        "state": "needs_review",
        "label": "needs review",
        "reason": malicious,
        "exit_code": EXIT_NEEDS_REVIEW,
        "run_id": "run-\x1b[31m\u202e-1",
        "profile": "workspace",
        "completed_checks": ["workspace_reader.content"],
        "outstanding_actions": ["action:0000000000000001"],
        "estimated_cost": "$0.000012 (12 micro-USD)",
        "actual_cost": "$0.000010 (10 micro-USD)",
        "issues": [
            {
                "action_id": "action:0000000000000001",
                "state": "BLOCKED",
                "reason": malicious,
                "run_id": "run-1",
            }
        ],
    }
    status_text = "\n".join(render_status_lines(status_payload))
    assert "status: needs_review" in status_text
    assert "terminal: NEEDS_REVIEW" in status_text
    assert "completed checks: workspace_reader.content" in status_text
    assert "outstanding actions: action:0000000000000001" in status_text
    assert "cost estimated: $0.000012 (12 micro-USD)" in status_text
    assert "cost actual: $0.000010 (10 micro-USD)" in status_text
    assert "exit code: 4" in status_text
    assert "needs review:" in status_text
    assert "\x1b" not in status_text and "\u202e" not in status_text
    assert "\\x1b" in status_text and "\\u202e" in status_text

    # Persisted artifacts contain only the safe whitelisted snapshot fields.
    paths = resolve_operator_paths(tmp_path / "state")
    snapshot = write_run_artifacts(
        paths,
        report=report,
        profile="workspace",
        scope_id="scope-safe",
        issues=[
            {
                "action_id": "action:0000000000000001",
                "state": "BLOCKED",
                "reason": "manual_reconciliation_required",
                "run_id": "run-1",
            }
        ],
    )
    assert snapshot["status"] == "NEEDS_REVIEW"
    assert snapshot["exit_code"] == EXIT_NEEDS_REVIEW
    assert snapshot["completed_checks"] == ["workspace_reader.content"]
    assert snapshot["outstanding_actions"] == ["action:0000000000000001"]
    stored = read_last_status(paths)
    assert stored is not None
    stored_text = json.dumps(stored, ensure_ascii=False)
    assert "RAW GOAL SECRET" not in stored_text
    assert "RAW SLOT SECRET" not in stored_text
    assert "sk-test-123456789" not in stored_text
    assert "\x1b" not in stored_text and "\u202e" not in stored_text
    assert stat.S_IMODE(paths.last_run_file.stat().st_mode) == 0o600
    sanitized = sanitize_json_value(
        {
            "reason": malicious,
            "nested": {"key\x1b": "value\u202e"},
            "values": ["ok", "bad\x07"],
        }
    )
    encoded = json.dumps(sanitized)
    assert "\\x1b" in encoded and "\\u202e" in encoded
    assert "\x1b" not in encoded and "\u202e" not in encoded and "\x07" not in encoded

    # Every shared fixture case renders with its matching label and exit code.
    for case in STATUS_FIXTURE["cases"]:
        case_report = {
            "status": case["status"],
            "reason": case["reason"],
            "verdicts": [
                {"state": "pass", "check_id": check} for check in case["completed_checks"]
            ],
            "outstanding_actions": list(case["outstanding_actions"]),
            "estimated_cost_micro_usd": case["estimated_cost_micro_usd"],
            "confirmed_cost_micro_usd": case["confirmed_cost_micro_usd"],
            "cost_micro_usd": case["estimated_cost_micro_usd"] + case["confirmed_cost_micro_usd"],
        }
        rendered = "\n".join(render_report_lines(case_report))
        expected_label = STATUS_FIXTURE["labels"][case["status"]]
        assert f"result: {expected_label} ({case['status']})" in rendered
        assert f"exit code: {case['exit_code']}" in rendered
        if case["completed_checks"]:
            assert ", ".join(case["completed_checks"]) in rendered
        if case["outstanding_actions"]:
            assert ", ".join(case["outstanding_actions"]) in rendered


def test_scope_store_persistence_and_import_side_effects(tmp_path: Path) -> None:
    paths = resolve_operator_paths(tmp_path / "state")
    store = ScopeStore(paths.scopes_file)
    first = store.load_or_create(
        profile="workspace",
        account="operator-local",
        roots=[str(tmp_path / "ws")],
        origins=[],
        windows=[],
        policy_rev=1,
    )
    assert stat.S_IMODE(paths.scopes_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(paths.root.stat().st_mode) == 0o700
    restarted = ScopeStore(paths.scopes_file).load_or_create(
        profile="workspace",
        account="operator-local",
        roots=[str(tmp_path / "ws")],
        origins=[],
        windows=[],
        policy_rev=1,
    )
    assert restarted.id == first.id
    other = ScopeStore(paths.scopes_file).load_or_create(
        profile="workspace",
        account="other-account",
        roots=[str(tmp_path / "ws")],
        origins=[],
        windows=[],
        policy_rev=1,
    )
    assert other.id != first.id
    data = json.loads(paths.scopes_file.read_text(encoding="utf-8"))
    assert data["v"] == 1 and len(data["scopes"]) == 2

    import_state = tmp_path / "import-state"
    env = _base_env(state_root=import_state, home=tmp_path / "home", path="/usr/bin:/bin")
    script = (
        "import os, socket, sys\n"
        "class BlockedSocket:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        raise AssertionError('socket opened during import')\n"
        "socket.socket = BlockedSocket\n"
        "import deskagent.cli\n"
        "import deskagent.operator.config\n"
        "import deskagent.operator.status\n"
        "import deskagent.operator.approval\n"
        "import deskagent.operator.session\n"
        "assert not os.path.exists(os.environ['DESKAGENT_STATE_ROOT'])\n"
        "assert 'playwright' not in sys.modules\n"
        "print('ok')\n"
    )
    imported = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30.0,
        check=False,
    )
    assert imported.returncode == 0, (imported.stdout, imported.stderr)
    assert imported.stdout.strip() == "ok"
    assert not import_state.exists()

    # Worker intent parser accepts only bounded trusted JSON and reviewed profiles.
    valid = parse_worker_intent(
        {
            "v": 1,
            "profile": "workspace",
            "goal": "Create draft",
            "slots": {"dest": "drafts/a.txt", "body": "body"},
            "workspace": str(tmp_path / "ws"),
            "skill": "workspace.create_draft",
        }
    )
    assert valid.profile == "workspace" and valid.explicit_skill == "workspace.create_draft"
    for bad in (
        {"v": 1, "profile": "/etc/passwd", "goal": "x", "slots": {}},
        {
            "v": 1,
            "profile": "workspace",
            "goal": "x",
            "slots": {"dest": "drafts/a.txt", "body": "b"},
            "workspace": str(tmp_path / "ws"),
            "unexpected": True,
        },
        {
            "v": 1,
            "profile": "workspace",
            "goal": "x",
            "slots": {"dest": "drafts/a.txt", "body": "b"},
            "workspace": str(tmp_path / "ws"),
            "skill": "orders.search",
        },
    ):
        with pytest.raises(OperatorUsageError):
            parse_worker_intent(bad)
    with pytest.raises(OperatorUsageError):
        parse_worker_intent(b"x" * 9000)


def test_cu15_safe_run_event_forwards_valid_remaining_goal_and_drops_invalid() -> None:
    import importlib.util
    from types import SimpleNamespace

    worker_path = REPO_ROOT / "packaging" / "macos" / "worker_entry.py"
    spec = importlib.util.spec_from_file_location("deskagent_worker_entry_cu15", worker_path)
    assert spec is not None and spec.loader is not None
    worker_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(worker_mod)

    valid_rg = {
        "v": 1,
        "skill_name": "orders.search",
        "version": 1,
        "digest": "a" * 64,
        "scope_hash": "b" * 64,
        "next_step_index": 1,
        "reason": "missing_anchor",
        "verified_steps": [{"step_index": 0, "check_id": "filter_matches"}],
        "remaining_steps": [
            {
                "step_index": 1,
                "op": "click",
                "anchor_id": "search",
                "check_id": "results_loaded",
            }
        ],
        "post_checks": ["search_results_match"],
    }
    outcome = SimpleNamespace(
        status="BLOCKED",
        exit_code=3,
        reason="missing_precondition",
        run_id="run-1",
        profile="orders",
        scope_id="scope-1",
        payload={
            "state": "blocked",
            "verdicts": [],
            "outstanding_actions": [],
            "estimated_cost_micro_usd": 0,
            "confirmed_cost_micro_usd": 0,
            "remaining_goal": valid_rg,
        },
    )
    event = worker_mod._safe_run_event(outcome)
    assert event["remaining_goal"] == valid_rg

    bad_outcome = SimpleNamespace(
        status="BLOCKED",
        exit_code=3,
        reason="missing_precondition",
        run_id="run-2",
        profile="orders",
        scope_id="scope-1",
        payload={
            "state": "blocked",
            "verdicts": [],
            "outstanding_actions": [],
            "estimated_cost_micro_usd": 0,
            "confirmed_cost_micro_usd": 0,
            "remaining_goal": {**valid_rg, "query": "CANARY_SECRET_123"},
        },
    )
    bad_event = worker_mod._safe_run_event(bad_outcome)
    assert "remaining_goal" not in bad_event
    assert "CANARY_SECRET_123" not in json.dumps(bad_event)
