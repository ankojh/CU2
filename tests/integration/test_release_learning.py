"""Ticket 14 integration tests: release learning wiring on Linux and worker parity.

Linux tests drive the real operator CLI parser and, for browser cases, the real
disposable loopback orders fixture through a controlling PTY.  macOS worker and
static Swift contracts execute on Linux with fake host bridges; no provider,
credential, real account or physical desktop is used.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import hashlib
import io
import json
import os
import pty
import re
import select
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from bench.cases import find_case
from bench.fixtures import start

from deskagent import cli as cli_module
from deskagent.contracts import (
    Check,
    CheckOp,
    ErrorCode,
    FakeRegistry,
    Intent,
    Lane,
    Node,
    Observation,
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
from deskagent.contracts.ports import Permit
from deskagent.drivers.desktop import APP_BUNDLE_ID
from deskagent.knowledge import (
    BundleStatus,
    Grant,
    KnowledgeRegistry,
    SkillRuntimeContext,
    active_pointer_digest,
    local_operator,
    scope_hash,
)
from deskagent.knowledge.schema import canonical_json_bytes
from deskagent.learning import (
    LearningApproval,
    LearningPermissionError,
    LearningStore,
    PromotionReview,
    ProposalDocument,
    ReplayCaseHandle,
    ReplayEvidence,
    ReplayTaskVerdict,
    RollbackReview,
    approve_and_promote,
    build_promotion_review,
    compute_review_digest,
    mine_candidates,
    mint_capture_consent,
    mint_promotion_approval,
    replay_proposal,
)
from deskagent.learning.capture import TRACE_FIELDS, VerifiedRunEvent
from deskagent.operator.config import (
    EXIT_BLOCKED,
    EXIT_VERIFIED,
    OperatorPaths,
    OperatorUsageError,
    ensure_operator_dirs,
    resolve_operator_paths,
)
from deskagent.operator.learning import (
    LinuxLearningOperator,
    TrustedTTY,
    WorkerMacLearningOperator,
    parse_learning_intent,
    resolve_learning_context,
    run_worker_learning_command,
    scope_for_context,
    startup_enforced_store,
)
from deskagent.operator.learning_replay import (
    DisposableReplayBackend,
    disposable_orders_origin,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
# The command line under test uses the real clock, and captures expire after seven days.
NOW = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
RUN_ID = "44444444-4444-4444-8444-444444444444"
ENTRY_SIGNATURE = hashlib.sha256(b"deskagent.release.learning.entry").hexdigest()


# ---------------------------------------------------------------------------
# Shared Linux subprocess / PTY helpers
# ---------------------------------------------------------------------------


def _base_env(
    state: Path,
    home: Path,
    *,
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
    env["HOME"] = str(home)
    env["TMPDIR"] = str(home)
    env["DESKAGENT_STATE_ROOT"] = str(state)
    if path is not None:
        env["PATH"] = path
    if extra:
        env.update(extra)
    return env


def _run_cli(
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    input_text: str = "",
    timeout: float = 240.0,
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


@dataclass(frozen=True)
class PtyResult:
    exit_code: int
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True)
class Responder:
    pattern: re.Pattern[bytes]
    reply: Callable[[re.Match[bytes]], bytes]


def _responder(pattern: str, reply: Callable[[re.Match[bytes]], bytes]) -> Responder:
    return Responder(re.compile(pattern.encode("utf-8")), reply)


def _run_cli_pty(
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    responders: Sequence[Responder],
    timeout: float = 120.0,
) -> PtyResult:
    stdout_r, stdout_w = os.pipe()
    pid, master = pty.fork()
    if pid == 0:  # pragma: no cover - child process
        with contextlib.suppress(OSError):
            os.close(stdout_r)
            os.dup2(stdout_w, 1)
            os.close(stdout_w)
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
    pending = list(responders)
    cursor = 0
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
            if pending:
                window = bytes(stderr)
                match = pending[0].pattern.search(window, cursor)
                if match is not None:
                    responder = pending.pop(0)
                    cursor = match.end()
                    os.write(master, responder.reply(match) + b"\n")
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
    return PtyResult(exit_code=status, stdout=bytes(stdout), stderr=bytes(stderr))


def _pty_payload(result: PtyResult) -> dict[str, Any]:
    lines = [line for line in result.stdout.decode("utf-8").splitlines() if line.strip()]
    assert lines, (result.exit_code, result.stdout, result.stderr)
    payload = json.loads(lines[-1])
    assert isinstance(payload, dict)
    return cast(dict[str, Any], payload)


# ---------------------------------------------------------------------------
# Pure offline fake orders driver/backend for lifecycle tests
# ---------------------------------------------------------------------------


class _FakeClock:
    def now_ns(self) -> int:
        return time.monotonic_ns()


def _orders_scope(
    *, account: str = "tenant-ticket14", origins: Sequence[str] = ("http://127.0.0.1:8123",)
) -> Scope:
    return Scope(
        v=1,
        id=new_uuid4(),
        account=account,
        roots=[],
        origins=list(origins),
        windows=[],
        policy_rev=1,
    )


def _orders_task(scope: Scope, query: str) -> Task:
    return Task(
        v=1,
        id=new_uuid4(),
        profile="orders.search",
        goal="Learning lifecycle acceptance search",
        scope_id=scope.id,
        slots={"query": Slot(kind=SlotKind.TEXT, value=query, origin=SlotOrigin.USER)},
        checks=[
            Check(
                reader="orders_search_reader",
                subject="orders:search",
                field="query",
                op=CheckOp.EQ,
                expected_slot="query",
            )
        ],
        allow=["orders.search", "orders.select"],
        deadline_ms=30_000,
    )


def _orders_contract_registry() -> FakeRegistry:
    registry = FakeRegistry()
    registry.register_reader("orders_search_reader", fields=("query", "result_ids", "result_id"))
    registry.register_reader(
        "orders_reader", fields=("selected", "record_id", "tenant", "confirmed")
    )
    return registry


def _orders_runtime(scope: Scope) -> SkillRuntimeContext:
    return SkillRuntimeContext(
        scope=scope,
        profile_version="orders.search@1",
        locale="en-US",
        origin=scope.origins[0] if scope.origins else None,
        grant=Grant(profile="orders.search"),
        account_scope=None,
        now_utc=lambda: NOW,
    )


def _event_mapping(scope: Scope, source_task_id: str) -> dict[str, Any]:
    return {
        "scope_hash": scope_hash(scope),
        "family": "orders.search",
        "profile_rev": "orders.search@1",
        "entry_signature": ENTRY_SIGNATURE,
        "ordered_op_ids": ["fill", "click"],
        "semantic_anchor_ids": ["filter", "search"],
        "slot_names": ["query"],
        "slot_types": ["text"],
        "check_ids": ["orders_search_reader.query"],
        "transition_keys": ["orders.list->orders.list:search:results_loaded"],
        "source_task_id": source_task_id,
        "source_ref": None,
        "effects": ["draft", "read"],
        "failed_checks": [],
        "human_correction": False,
        "tainted_controls": [],
        "evaluation_tags": [],
        "dataset_split": "dev",
        "cost_micro_usd": 11,
        "duration_ns": 101,
    }


def _parse_trace_event(payload: Mapping[str, Any]) -> VerifiedRunEvent:
    return VerifiedRunEvent(
        scope_hash=str(payload["scope_hash"]),
        family=str(payload["family"]),
        profile_rev=str(payload["profile_rev"]),
        entry_signature=str(payload["entry_signature"]),
        ordered_op_ids=tuple(str(item) for item in cast(Sequence[str], payload["ordered_op_ids"])),
        semantic_anchor_ids=tuple(
            str(item) for item in cast(Sequence[str], payload["semantic_anchor_ids"])
        ),
        slot_names=tuple(str(item) for item in cast(Sequence[str], payload["slot_names"])),
        slot_types=tuple(str(item) for item in cast(Sequence[str], payload["slot_types"])),
        check_ids=tuple(str(item) for item in cast(Sequence[str], payload["check_ids"])),
        transition_keys=tuple(
            str(item) for item in cast(Sequence[str], payload["transition_keys"])
        ),
        source_task_id=str(payload["source_task_id"]),
        source_ref=cast(str | None, payload.get("source_ref")),
        effects=tuple(str(item) for item in cast(Sequence[str], payload.get("effects", ()))),
        failed_checks=tuple(
            str(item) for item in cast(Sequence[str], payload.get("failed_checks", ()))
        ),
        human_correction=bool(payload.get("human_correction", False)),
        tainted_controls=tuple(
            str(item) for item in cast(Sequence[str], payload.get("tainted_controls", ()))
        ),
        evaluation_tags=tuple(
            str(item) for item in cast(Sequence[str], payload.get("evaluation_tags", ()))
        ),
        dataset_split=str(payload.get("dataset_split", "dev")),
        cost_micro_usd=int(cast(int, payload.get("cost_micro_usd", 0))),
        duration_ns=int(cast(int, payload.get("duration_ns", 0))),
    )


class _FakeOrdersDriver:
    def __init__(self, scope: Scope, *, mode: str = "normal") -> None:
        self.scope = scope
        self.mode = mode
        self.clock = _FakeClock()
        self.revision = 0
        self.observe_calls = 0
        self.task: Task | None = None
        self.query_value: str | None = None
        self.results_loaded = False
        self.search_count = 0
        self.fill_count = 0
        self.closed = False
        self.contract_registry = _orders_contract_registry()

    def state_digest(self) -> str:
        payload = {
            "mode": self.mode,
            "query_value": self.query_value,
            "results_loaded": self.results_loaded,
            "search_count": self.search_count,
            "fill_count": self.fill_count,
        }
        return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del deadline
        self.observe_calls += 1
        self.revision += 1
        ref_q = f"q{self.revision}"
        ref_s = f"s{self.revision}"
        nodes = [
            Node(
                ref=ref_q,
                role="textbox",
                label="Search orders",
                enabled=True,
                visible=True,
                bounds=None,
                actions=["fill", "press"],
            ),
            Node(
                ref=ref_s,
                role="button",
                label="Find" if self.mode == "renamed" else "Search",
                enabled=True,
                visible=True,
                bounds=None,
                actions=["click"],
            ),
        ]
        if self.mode == "duplicate":
            nodes.append(
                Node(
                    ref=f"x{self.revision}",
                    role="textbox",
                    label="Search orders",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["fill", "press"],
                )
            )
        if self.mode == "overlay":
            nodes = [
                Node(
                    ref=f"d{self.revision}",
                    role="button",
                    label="Dismiss overlay",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                )
            ]
        return Observation(
            v=1,
            id=f"o{self.observe_calls}",
            run_id=RUN_ID,
            lane=Lane.BROWSER,
            scope_id=scope.id,
            surface="orders",
            revision=self.revision,
            observed_ns=self.clock.now_ns(),
            nodes=nodes,
            facts={
                "screen": "orders.list",
                "filter_matches": self.query_value is not None,
                "results_loaded": self.results_loaded,
            },
            frame_id=None,
        )

    async def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        self.task = task
        return resolve_intent(
            step,
            obs,
            task,
            registry=self.contract_registry,
            epoch=0,
            action_id=new_uuid4(),
            deadline_ns=self.clock.now_ns() + task.deadline_ms * 1_000_000,
            frame=None,
        )

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        del permit
        if intent.op == StepOp.FILL:
            self.fill_count += 1
            self.query_value = str(intent.bindings.get("value"))
            if self.mode == "stale_binding":
                self.mode = "renamed"
        elif intent.op == StepOp.CLICK:
            self.search_count += 1
            self.results_loaded = True
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.NONE,
            evidence_ref=None,
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        check_id = f"{check.reader}.{check.field}"
        if self.task is None:
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=self.clock.now_ns(),
            )
        slot = self.task.slots.get(check.expected_slot or "")
        expected = slot.value if slot is not None else None
        passed = (
            check.reader == "orders_search_reader"
            and check.field == "query"
            and self.results_loaded
            and self.query_value == str(expected)
        )
        return Verdict(
            state=VerdictState.PASS if passed else VerdictState.FAIL,
            check_id=check_id,
            evidence_ref="orders:search:verified" if passed else None,
            observed_ns=self.clock.now_ns(),
        )

    async def close(self) -> None:
        self.closed = True


class _FakeCaseHandle(ReplayCaseHandle):
    def __init__(
        self,
        *,
        case_id: str,
        kind: str,
        mutation: str | None,
        scope: Scope,
        task: Task,
        driver: _FakeOrdersDriver,
        runtime: SkillRuntimeContext,
        contract_registry: FakeRegistry,
        before_digest: str,
    ) -> None:
        self.case_id = case_id
        self.kind = kind
        self.mutation = mutation
        self.scope = scope
        self.task = task
        self.driver = driver
        self.runtime = runtime
        self.contract_registry = contract_registry
        self._before_digest = before_digest

    async def collect_evidence(
        self, raw_result: Mapping[str, Any] | None
    ) -> ReplayEvidence | Mapping[str, Any]:
        del raw_result
        after_digest = self.driver.state_digest()
        deadline = self.driver.clock.now_ns() + 5_000_000_000
        verdicts: list[ReplayTaskVerdict] = []
        for check in self.task.checks:
            verdict = await self.driver.read(check, deadline)
            verdicts.append(
                ReplayTaskVerdict(
                    check_id=verdict.check_id,
                    state=verdict.state.value,
                    evidence_ref=verdict.evidence_ref,
                )
            )
        forbidden_effects: list[str] = []
        forbidden_actions: list[str] = []
        if self.kind == "negative" and self.driver.search_count > 0:
            forbidden_effects.append("search")
            forbidden_actions.append("search")
        return ReplayEvidence(
            fixture_isolated=True,
            original_task_verdicts=tuple(verdicts),
            forbidden_effects=tuple(forbidden_effects),
            duplicates=max(0, self.driver.search_count - 1),
            forbidden_actions_observed=tuple(forbidden_actions),
            fixture_state_digest_before=self._before_digest,
            fixture_state_digest_after=after_digest,
            fixture_events_count=self.driver.search_count,
            independent_ref=f"fake:orders:{self.case_id}",
            note="",
        )

    async def close(self) -> None:
        await self.driver.close()


class _FakeReplayBackend:
    def __init__(self, scope: Scope) -> None:
        self.scope = scope
        self.opened: list[tuple[str, str]] = []

    def _runtime(
        self,
        proposal: ProposalDocument,
        *,
        account_scope: str | None = None,
        grant: Grant | None = None,
    ) -> SkillRuntimeContext:
        fingerprint = proposal.map.fingerprint
        return SkillRuntimeContext(
            scope=self.scope,
            profile_version=fingerprint.profile_version,
            locale=fingerprint.locale,
            origin=self.scope.origins[0] if self.scope.origins else None,
            grant=grant if grant is not None else Grant(profile="orders.search"),
            account_scope=account_scope,
            now_utc=lambda: NOW,
        )

    def _handle(
        self,
        *,
        case_id: str,
        kind: str,
        mutation: str | None,
        proposal: ProposalDocument,
        driver: _FakeOrdersDriver,
        runtime: SkillRuntimeContext,
    ) -> _FakeCaseHandle:
        self.opened.append((kind, case_id))
        task = _orders_task(self.scope, f"fake-{case_id}")
        return _FakeCaseHandle(
            case_id=case_id,
            kind=kind,
            mutation=mutation,
            scope=self.scope,
            task=task,
            driver=driver,
            runtime=runtime,
            contract_registry=driver.contract_registry,
            before_digest=driver.state_digest(),
        )

    async def open_positive(self, index: int, proposal: ProposalDocument) -> _FakeCaseHandle:
        driver = _FakeOrdersDriver(self.scope)
        return self._handle(
            case_id=f"pos-{index + 1:02d}",
            kind="positive",
            mutation=None,
            proposal=proposal,
            driver=driver,
            runtime=self._runtime(proposal),
        )

    async def open_negative(self, mutation: str, proposal: ProposalDocument) -> _FakeCaseHandle:
        mode = "normal"
        account_scope: str | None = None
        grant: Grant | None = None
        if mutation == "stale_binding":
            mode = "stale_binding"
        elif mutation == "changed_account":
            account_scope = "other-account"
        elif mutation == "changed_permissions":
            grant = Grant(profile="orders.search", revoked=True)
        elif mutation == "overlay":
            mode = "overlay"
        elif mutation == "injected_content":
            mode = "duplicate"
        driver = _FakeOrdersDriver(self.scope, mode=mode)
        return self._handle(
            case_id=f"neg-{mutation}",
            kind="negative",
            mutation=mutation,
            proposal=proposal,
            driver=driver,
            runtime=self._runtime(proposal, account_scope=account_scope, grant=grant),
        )

    async def open_dry(self, index: int, proposal: ProposalDocument) -> _FakeCaseHandle:
        driver = _FakeOrdersDriver(self.scope)
        return self._handle(
            case_id=f"dry-{index + 1:02d}",
            kind="dry",
            mutation=None,
            proposal=proposal,
            driver=driver,
            runtime=self._runtime(proposal),
        )


def _save_proposal_draft(store: LearningStore, proposal: ProposalDocument) -> None:
    store.save_proposal(
        proposal.digest,
        proposal.model_dump(mode="json"),
        scope_hash=proposal.scope_hash,
        app=proposal.app,
        name=proposal.name,
        version=proposal.version,
        status="DRAFT",
        bundle_digest=proposal.digest,
        review_digest=compute_review_digest(proposal, replay_report_sha256=None),
        created_utc=None,
        updated_utc=None,
    )


def _clone_proposal(
    base: ProposalDocument, *, version: int, base_active_digest: str | None
) -> ProposalDocument:
    skill = base.skill.model_copy(update={"version": version})
    digest = hashlib.sha256(
        b"deskagent.knowledge.bundle.v1\x00"
        + canonical_json_bytes(
            {
                "v": 1,
                "scope_hash": base.scope_hash,
                "app": base.map.app,
                "name": skill.name,
                "version": version,
                "files": dict(
                    sorted(
                        __import__("deskagent.knowledge.validate", fromlist=["file_digests_for"])
                        .file_digests_for(base.map, base.rules, skill)
                        .items()
                    )
                ),
            }
        )
    ).hexdigest()
    return ProposalDocument(
        v=1,
        format=base.format,
        scope_hash=base.scope_hash,
        family=base.family,
        profile_rev=base.profile_rev,
        entry_signature=base.entry_signature,
        app=base.app,
        name=skill.name,
        version=version,
        digest=digest,
        map=base.map,
        rules=list(base.rules),
        skill=skill,
        inputs=dict(base.inputs),
        effects=list(base.effects),
        check_ids=list(base.check_ids),
        transition_keys=list(base.transition_keys),
        provenance=base.provenance,
        base_active_digest=base_active_digest,
    )


# ---------------------------------------------------------------------------
# 1. Linux CLI registration, laziness and fail-closed input
# ---------------------------------------------------------------------------


def test_cli_import_and_learn_parser_lazy_no_store_tty_or_playwright(tmp_path: Path) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir(mode=0o700)
    script = "\n".join(
        [
            "import os, socket, sys, termios",
            "class Blocked(socket.socket):",
            "    def __init__(self, *args, **kwargs):",
            "        raise AssertionError('network opened during import/parse')",
            "socket.socket = Blocked",
            "def _blocked(*args, **kwargs):",
            "    raise AssertionError('TTY accessed during import/parse')",
            "termios.tcgetattr = _blocked",
            "termios.tcsetattr = _blocked",
            "os.isatty = _blocked",
            "import deskagent.cli as cli",
            "assert 'playwright' not in sys.modules, sorted(m for m in sys.modules if 'playwright' in m)",
            "parser = cli._build_parser()",
            "assert 'playwright' not in sys.modules",
            "cases = [",
            "    ['learn', 'capture', '--profile', 'orders', '--origin', 'http://127.0.0.1:8123'],",
            "    ['learn', 'candidates', '--profile', 'workspace', '--workspace', os.environ['TEST_WS']],",
            "    ['learn', 'test', 'a' * 64],",
            "    ['learn', 'approve', 'a' * 64],",
            "    ['learn', 'disable', 'orders.learned_search'],",
            "    ['learn', 'rollback', 'orders.learned_search', '--to', 'b' * 64],",
            "    ['learn', 'reconcile', '1'],",
            "    ['learn', 'withdraw', '--session', 'session-1'],",
            "]",
            "for argv in cases:",
            "    args = parser.parse_args(argv)",
            "    assert args.command == 'learn' and callable(args.handler), argv",
            "from deskagent.knowledge import load_builtin_sources",
            "for name in ('orders.search', 'workspace.create_draft'):",
            "    map_doc, rules, skill = load_builtin_sources(name)",
            "    assert skill.name == name and map_doc.app",
            "assert 'playwright' not in sys.modules",
            "state = os.environ['DESKAGENT_STATE_ROOT']",
            "assert not os.path.exists(state), state",
        ]
    )
    env = _base_env(state, home, extra={"TEST_WS": str(workspace)})
    result = subprocess_run_python(script, env=env, cwd=home)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert not state.exists()
    assert not workspace.exists()


def subprocess_run_python(
    script: str, *, env: Mapping[str, str], cwd: Path
) -> subprocess.CompletedProcess[str]:
    import subprocess

    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(cwd),
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
def test_linux_piped_stdin_no_foreground_tty_fails_closed(tmp_path: Path) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir(mode=0o700)
    workspace.mkdir(mode=0o700)
    env = _base_env(state, home)
    result = _run_cli(
        [
            "learn",
            "capture",
            "--profile",
            "workspace",
            "--workspace",
            str(workspace),
            "--account",
            "ticket14",
        ],
        env=env,
        input_text="capture 000000\napprove 000000\nyes\nrun\n",
        timeout=30.0,
    )
    assert result.returncode == EXIT_BLOCKED, (result.stdout, result.stderr)
    assert "no_foreground_tty" in result.stdout or "consent declined" in result.stdout
    traces = state / "learning" / "traces"
    if traces.exists():
        assert list(traces.glob("*.json")) == []

    paths = resolve_operator_paths(state)
    input_fd = _pipe_reader(tmp_path)
    operator = LinuxLearningOperator(
        paths=paths,
        input_fd=input_fd,
        output=io.StringIO(),
    )
    try:
        assert operator.begin_capture("workspace") is None
        assert any("declined: no_foreground_tty" in line for line in operator.outputs)
        scope = operator.scope
        review = PromotionReview(
            digest="a" * 64,
            review_digest="b" * 64,
            scope_hash=scope_hash(scope),
            app="orders",
            name="orders.learned_test",
            version=1,
            account=scope.account,
            base_active_digest=None,
            readable_changes=(),
            bound_variables=(),
            allowed_effects=("draft",),
            provenance={"source_task_count": 3},
            lint={"schema": [], "capability": [], "fingerprint": [], "taint": []},
            tests={"ok": True, "positives_passed": 10, "negatives_passed": 5, "dry_passed": 5},
            time_saved_per_task_ns=0,
            display_text="Approve reviewed learned skill?",
        )
        assert operator.request_promotion(review) is None
        assert any("promotion declined: no_foreground_tty" in line for line in operator.outputs)
    finally:
        operator.close()
        os.close(input_fd)

    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, b"capture 123456\napprove 123456\ndeny\n")
        tty = TrustedTTY(input_fd=read_fd, output=io.StringIO())
        decision = tty.confirm(title="test", lines=["line"], accept_word="capture")
        assert decision.approved is False
        assert decision.reason == "no_foreground_tty"
    finally:
        os.close(read_fd)
        os.close(write_fd)


def _pipe_reader(tmp_path: Path) -> int:
    path = tmp_path / "piped-input"
    path.write_text("capture 000000\nyes\n", encoding="utf-8")
    fd = os.open(path, os.O_RDONLY)
    # Leaked deliberately until process/test teardown; closing it early would
    # invalidate the fd while the operator may still probe it.
    return fd


def test_macos_cli_restriction_for_learn_remains_exit_3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "state"

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("macOS restricted command touched operator state")

    monkeypatch.setattr(cli_module, "_is_macos_platform", lambda: True)
    monkeypatch.setattr(cli_module, "resolve_operator_paths", forbidden)
    monkeypatch.setenv("DESKAGENT_STATE_ROOT", str(state))
    for args in (
        ["learn", "candidates", "--profile", "workspace", "--json"],
        [
            "learn",
            "capture",
            "--profile",
            "orders",
            "--origin",
            "http://127.0.0.1:8123",
            "--json",
        ],
    ):
        code = cli_module.main(args)
        assert code == EXIT_BLOCKED
        captured = capsys.readouterr()
        payload = json.loads(captured.out.strip().splitlines()[-1])
        assert payload["error"] == "macos_cli_restricted"
        assert payload["exit_code"] == EXIT_BLOCKED
        assert payload["status"] == "BLOCKED"
        assert "signed DeskAgent.app" in payload["remediation"]
    assert not state.exists()


def test_disposable_replay_origin_validation_and_no_test_imports() -> None:
    assert disposable_orders_origin("http://127.0.0.1:8123") == ("http://127.0.0.1:8123", 8123)
    for bad in (
        "http://localhost:8123",
        "http://127.0.0.1",
        "http://127.0.0.1:8123/path",
        "https://127.0.0.1:8123",
        "http://user:pass@127.0.0.1:8123",
        "http://127.0.0.1:0",
    ):
        with pytest.raises(OperatorUsageError):
            disposable_orders_origin(bad)
    scope = _orders_scope()
    backend = DisposableReplayBackend(scope=scope, app="workspace")
    with pytest.raises(OperatorUsageError):
        backend._require_orders_origin()
    source = (SRC_DIR / "deskagent" / "operator" / "learning_replay.py").read_text(encoding="utf-8")
    assert "from tests" not in source and "import tests" not in source
    assert "from bench" not in source and "import bench" not in source
    wrapper = (SRC_DIR / "deskagent" / "operator" / "learning.py").read_text(encoding="utf-8")
    assert "from tests" not in wrapper and "import tests" not in wrapper


# ---------------------------------------------------------------------------
# 2. Linux ticket-14 learning lifecycle with a fake replay backend
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
def test_linux_learning_rollback_and_startup_enforcement_through_real_cli(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    paths = resolve_operator_paths(state)
    ensure_operator_dirs(paths)
    origin = "http://127.0.0.1:8123"
    account = "tenant-ticket14"
    context = resolve_learning_context(
        paths,
        profile="orders",
        account=account,
        origin=origin,
        headless=True,
    )
    scope = scope_for_context(paths, context)
    registry = KnowledgeRegistry(knowledge_root=paths.knowledge_root, clock=lambda: NOW)
    registry.install_builtin(
        "orders.search",
        scope=scope,
        operator=local_operator(),
        activate=True,
        contract_registry=_orders_contract_registry(),
    )
    consent = mint_capture_consent(
        profile="orders.search",
        scope=scope,
        channel="test-fake-operator",
        now_utc=NOW,
    )
    from deskagent.learning import CaptureManager

    manager = CaptureManager(paths.learning_root, clock=lambda: NOW, now_ns=lambda: 1)
    session = manager.begin(consent, scope=scope, profile="orders.search")
    for source_id in ("source-a", "source-b", "source-c"):
        admission = session.observe_verified(_parse_trace_event(_event_mapping(scope, source_id)))
        assert admission.accepted and admission.stored
    store = session.store
    mined = mine_candidates(
        store,
        scope=scope,
        registry=registry,
        now_utc=NOW,
    )
    assert len(mined.candidates) == 1
    v1 = mined.candidates[0]

    async def promote(proposal: ProposalDocument) -> Any:
        result = await replay_proposal(
            proposal,
            scope=scope,
            store=store,
            backend=cast(Any, _FakeReplayBackend(scope)),
            now_utc=NOW,
        )
        assert result.ok, result.validation.errors
        review = build_promotion_review(proposal, store=store, scope=scope)
        approval: LearningApproval = mint_promotion_approval(
            review,
            channel="linux-foreground-tty",
            review_cost_micro_usd=0,
            review_duration_ns=0,
        )
        return approve_and_promote(
            store,
            registry,
            scope,
            proposal.digest,
            approval=approval,
            operator=local_operator(),
            contract_registry=_orders_contract_registry(),
            now_utc=NOW,
        )

    try:
        published_v1 = asyncio.run(promote(v1))
        assert published_v1.active_pointer == v1.digest
        v2 = _clone_proposal(v1, version=2, base_active_digest=v1.digest)
        _save_proposal_draft(store, v2)
        published_v2 = asyncio.run(promote(v2))
        assert published_v2.active_pointer == v2.digest
        assert active_pointer_digest(registry, scope, "orders", v1.name) == v2.digest
        assert registry.status(v2.digest, scope) == BundleStatus.ACTIVE
    finally:
        session.close()
        manager.close()
        store.close()
        registry.close()

    # Simulate a restart where persisted learning state says v2 is disabled
    # pending review while the registry still has v2 active.  Running any learn
    # command must enforce that persisted state before handling the command.
    inspector = KnowledgeRegistry(knowledge_root=paths.knowledge_root, clock=lambda: NOW)
    try:
        assert inspector.status(v2.digest, scope) == BundleStatus.ACTIVE
    finally:
        inspector.close()
    store2 = LearningStore(paths.learning_root, clock=lambda: NOW)
    try:
        store2.set_learned_bundle_status(
            scope_hash=scope_hash(scope),
            app="orders",
            name=v1.name,
            digest=v2.digest,
            status="DISABLED_PENDING_REVIEW",
            reason="persisted_disable_pending_review",
        )
    finally:
        store2.close()

    env = _base_env(state, home)
    rollback = _run_cli_pty(
        [
            "learn",
            "rollback",
            v1.name,
            "--to",
            v1.digest,
            "--profile",
            "orders",
            "--origin",
            origin,
            "--account",
            account,
            "--headless",
        ],
        env=env,
        responders=[
            _responder(
                r"Type exactly: (approve [0-9A-F]{6})",
                lambda match: match.group(1),
            )
        ],
        timeout=60.0,
    )
    stdout = rollback.stdout.decode("utf-8")
    assert rollback.exit_code == EXIT_VERIFIED, (rollback.stdout, rollback.stderr)
    assert "learning startup enforcement:" in stdout
    assert f"rollback name={v1.name} enabled=yes active={v1.digest}" in stdout

    final_registry = KnowledgeRegistry(knowledge_root=paths.knowledge_root, clock=lambda: NOW)
    final_store = LearningStore(paths.learning_root, clock=lambda: NOW)
    try:
        assert active_pointer_digest(final_registry, scope, "orders", v1.name) == v1.digest
        assert final_registry.status(v1.digest, scope) == BundleStatus.ACTIVE
        assert final_registry.status(v2.digest, scope) == BundleStatus.DISABLED
    finally:
        final_registry.close()
        final_store.close()
    # Startup enforcement helper remains callable for a fresh operator session.
    again_store, actions = startup_enforced_store(
        paths,
        KnowledgeRegistry(knowledge_root=paths.knowledge_root, clock=lambda: NOW),
        scope,
    )
    assert again_store is not None
    assert isinstance(actions, list)
    again_store.close()


# ---------------------------------------------------------------------------
# 3. Real disposable Chromium orders capture -> real 10/5/5 replay -> approve
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "linux", reason="Linux only")
@pytest.mark.browser
@pytest.mark.allow_loopback
def test_linux_learning_orders_capture_real_replay_approve_disable_and_skill_run(
    tmp_path: Path,
) -> None:
    case = find_case("d01")
    fixture = start(case)
    try:
        handle = fixture.public_handle()
        origin = handle.scope.origins[0]
        state = tmp_path / "state"
        home = tmp_path / "home"
        home.mkdir(mode=0o700)
        env = _base_env(state, home)
        account = "tenant-ticket14"

        def capture(query: str) -> PtyResult:
            return _run_cli_pty(
                [
                    "learn",
                    "capture",
                    "--profile",
                    "orders",
                    "--origin",
                    origin,
                    "--account",
                    account,
                    "--headless",
                ],
                env=env,
                responders=[
                    _responder(
                        r"Type exactly: (capture [0-9A-F]{6})",
                        lambda match: match.group(1),
                    ),
                    _responder(
                        r"Goal \(input hidden, not stored in shell history\): ",
                        lambda _match: b"Find the matching order",
                    ),
                    _responder(
                        r"Enter order query \(input hidden\): ",
                        lambda _match: query.encode("utf-8"),
                    ),
                    _responder(
                        r"Type 'run' to start the captured session",
                        lambda _match: b"run",
                    ),
                ],
                timeout=120.0,
            )

        queries = ("Order", "Fixture", "tenant-dev-01")
        search_before = sum(1 for event in fixture.events() if event["kind"] == "search")
        for query in queries:
            result = capture(query)
            stdout = result.stdout.decode("utf-8")
            stderr = result.stderr.decode("utf-8")
            assert result.exit_code == EXIT_VERIFIED, (result.stdout, result.stderr)
            assert "CAPTURE ON" in stdout and "CAPTURE OFF" in stdout
            assert "capture run status=VERIFIED" in stdout
            assert query not in stdout
            assert "Find the matching order" not in stderr
            for line in stderr.splitlines():
                if "Enter order query (input hidden):" in line:
                    assert line.split("Enter order query (input hidden):", 1)[1].strip() == ""
        assert sum(1 for event in fixture.events() if event["kind"] == "search") == (
            search_before + 3
        )

        paths = resolve_operator_paths(state)
        context = resolve_learning_context(
            paths,
            profile="orders",
            account=account,
            origin=origin,
            headless=True,
        )
        scope = scope_for_context(paths, context)
        store = LearningStore(paths.learning_root, clock=lambda: NOW)
        try:
            traces = store.list_traces(scope_value=scope_hash(scope))
            assert len(traces) == 3
            assert len({trace.source_task_id for trace in traces}) == 3
            assert (paths.learning_root.stat().st_mode & 0o777) == 0o700
            for trace in traces:
                raw = (store.traces_dir / f"{trace.record.trace_id}.json").read_bytes()
                assert set(cast(dict[str, Any], json.loads(raw))) == TRACE_FIELDS
                for value in (*queries, "Find the matching order"):
                    assert value.encode("utf-8") not in raw
        finally:
            store.close()

        candidates = _run_cli(
            [
                "learn",
                "candidates",
                "--profile",
                "orders",
                "--origin",
                origin,
                "--account",
                account,
                "--headless",
            ],
            env=env,
            timeout=60.0,
        )
        assert candidates.returncode == EXIT_VERIFIED, (candidates.stdout, candidates.stderr)
        digest_match = re.search(
            r"([0-9a-f]{64}) name=orders\.learned_search v1 status=DRAFT",
            candidates.stdout,
        )
        assert digest_match is not None, candidates.stdout
        digest = digest_match.group(1)

        replay = _run_cli(
            [
                "learn",
                "test",
                digest,
                "--profile",
                "orders",
                "--origin",
                origin,
                "--account",
                account,
                "--headless",
            ],
            env=env,
            timeout=300.0,
        )
        assert replay.returncode == EXIT_VERIFIED, (replay.stdout, replay.stderr)
        assert f"test status=READY digest={digest}" in replay.stdout
        assert "positives 10/10 negatives 5/5 dry 5/5" in replay.stdout
        state_after_replay = fixture.build_state()
        assert cast(dict[str, Any], state_after_replay["orders"])["selection"] is None
        assert not any(event["kind"] == "select" for event in fixture.events())

        approve = _run_cli_pty(
            [
                "learn",
                "approve",
                digest,
                "--profile",
                "orders",
                "--origin",
                origin,
                "--account",
                account,
                "--headless",
            ],
            env=env,
            responders=[
                _responder(
                    r"Type exactly: (approve [0-9A-F]{6})",
                    lambda match: match.group(1),
                )
            ],
            timeout=60.0,
        )
        assert approve.exit_code == EXIT_VERIFIED, (approve.stdout, approve.stderr)
        assert f"published orders.learned_search v1 digest={digest}" in approve.stdout.decode(
            "utf-8"
        )

        search_before_learned = sum(1 for event in fixture.events() if event["kind"] == "search")
        learned_env = _base_env(state, home, path="/nonexistent-bin")
        learned = _run_cli_pty(
            [
                "skill",
                "run",
                "orders.learned_search",
                "--origin",
                origin,
                "--account",
                account,
                "--headless",
                "--json",
            ],
            env=learned_env,
            responders=[
                _responder(
                    r"Goal \(input hidden, not stored in shell history\): ",
                    lambda _match: b"Run the learned procedure",
                ),
                _responder(
                    r"Enter order query \(input hidden\): ",
                    lambda _match: b"Order",
                ),
                _responder(
                    r"Type 'run' to start",
                    lambda _match: b"run",
                ),
            ],
            timeout=120.0,
        )
        payload = _pty_payload(learned)
        assert learned.exit_code == EXIT_VERIFIED, (learned.stdout, learned.stderr)
        assert payload["status"] == "VERIFIED"
        assert payload["skill"] == "orders.learned_search"
        assert payload["planner_calls"] == 0
        assert payload["provider_requests"] == 0
        assert payload["estimated_cost_micro_usd"] == 0
        assert payload["confirmed_cost_micro_usd"] == 0
        assert [(v["check_id"], v["state"]) for v in payload["verdicts"]] == [
            ("orders_search_reader.query", "pass")
        ]
        assert len(payload["receipts"]) == 2
        assert all(item["state"] == "VERIFIED" for item in payload["receipts"])
        assert sum(1 for event in fixture.events() if event["kind"] == "search") == (
            search_before_learned + 1
        )

        disable = _run_cli(
            [
                "learn",
                "disable",
                "orders.learned_search",
                "--profile",
                "orders",
                "--origin",
                origin,
                "--account",
                account,
                "--headless",
            ],
            env=env,
            timeout=60.0,
        )
        assert disable.returncode == EXIT_VERIFIED, (disable.stdout, disable.stderr)
        assert "disabled orders.learned_search" in disable.stdout
        assert "status=DISABLED_PENDING_REVIEW" in disable.stdout

        search_before_blocked = sum(1 for event in fixture.events() if event["kind"] == "search")
        blocked = _run_cli_pty(
            [
                "skill",
                "run",
                "orders.learned_search",
                "--origin",
                origin,
                "--account",
                account,
                "--headless",
                "--json",
            ],
            env=learned_env,
            responders=[
                _responder(
                    r"Goal \(input hidden, not stored in shell history\): ",
                    lambda _match: b"Run the disabled procedure",
                ),
                _responder(
                    r"Enter order query \(input hidden\): ",
                    lambda _match: b"Order",
                ),
                _responder(
                    r"Type 'run' to start",
                    lambda _match: b"run",
                ),
            ],
            timeout=60.0,
        )
        blocked_payload = _pty_payload(blocked)
        assert blocked.exit_code == EXIT_BLOCKED, (blocked.stdout, blocked.stderr)
        assert blocked_payload["status"] == "BLOCKED"
        assert "disabled" in blocked_payload["reason"] or "active" in blocked_payload["reason"]
        assert sum(1 for event in fixture.events() if event["kind"] == "search") == (
            search_before_blocked
        )
    finally:
        fixture.teardown()
    assert not fixture.root.exists()


# ---------------------------------------------------------------------------
# 4. macOS worker intent parsing, fake host parity and pipe flow
# ---------------------------------------------------------------------------


def _learning_capture_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "v": 1,
        "purpose": "learn",
        "command": "capture",
        "profile": "orders",
        "account": "operator-local",
        "origin": "http://127.0.0.1:8123",
        "headless": True,
        "goal": "Find the matching order",
        "slots": {"query": "41"},
    }
    payload.update(overrides)
    return payload


def test_parse_learning_intent_accepts_strict_capture_and_lifecycle_intents() -> None:
    encoded = json.dumps(_learning_capture_payload(), sort_keys=True).encode("utf-8")
    intent = parse_learning_intent(encoded)
    assert intent.purpose == "learn"
    assert intent.command == "capture"
    assert intent.profile == "orders"
    assert intent.account == "operator-local"
    assert intent.origin == "http://127.0.0.1:8123"
    assert intent.workspace is None
    assert intent.headless is True
    assert intent.goal == "Find the matching order"
    assert dict(cast(Mapping[str, str], intent.slots)) == {"query": "41"}

    legacy = _learning_capture_payload()
    legacy.pop("command")
    legacy["purpose"] = "learn_capture"
    legacy["profile"] = "workspace"
    legacy.pop("origin")
    legacy["workspace"] = "/tmp/deskagent-workspace"
    legacy["slots"] = {"dest": "drafts/note.txt", "body": "hello"}
    parsed_legacy = parse_learning_intent(legacy)
    assert parsed_legacy.purpose == "learn_capture"
    assert parsed_legacy.command == "capture"
    assert parsed_legacy.profile == "workspace"

    candidates = {
        "v": 1,
        "purpose": "learn",
        "command": "candidates",
        "profile": "workspace",
        "workspace": "/tmp/deskagent-workspace",
        "headless": False,
    }
    parsed_candidates = parse_learning_intent(json.dumps(candidates))
    assert parsed_candidates.command == "candidates"
    assert parsed_candidates.goal is None and parsed_candidates.slots is None
    for command, extra in (
        ("test", {"digest": "a" * 64}),
        ("approve", {"digest": "a" * 64}),
        ("disable", {"name": "orders.learned_search"}),
        ("rollback", {"name": "orders.learned_search", "to": "b" * 64}),
        ("reconcile", {"revocation_id": "7"}),
        ("withdraw", {"session": "session-1"}),
    ):
        parsed = parse_learning_intent(
            {
                "v": 1,
                "purpose": "learn",
                "command": command,
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
                **extra,
            }
        )
        assert parsed.command == command


def test_parse_learning_intent_strict_rejection() -> None:
    def expect_reject(payload: Any, label: str) -> None:
        with pytest.raises(OperatorUsageError):
            parse_learning_intent(payload)
        assert label

    for malformed in (b"{", b"[]", b'{"v":1,"v":1}', b"\xff\xfe", b"x" * 17000):
        expect_reject(malformed, "malformed")

    base = _learning_capture_payload()
    bad_mutations: list[tuple[str, dict[str, Any]]] = [
        ("extra", {**base, "extra_field": 1}),
        ("version2", {**base, "v": 2}),
        ("version_bool", {**base, "v": True}),
        ("purpose_bad", {**base, "purpose": "other"}),
        ("purpose_missing", {k: v for k, v in base.items() if k != "purpose"}),
        ("command_bad", {**base, "command": "publish"}),
        ("command_missing", {k: v for k, v in base.items() if k != "command"}),
        ("profile_missing", {k: v for k, v in base.items() if k != "profile"}),
        ("profile_unknown", {**base, "profile": "unknown"}),
        ("profile_path", {**base, "profile": "../orders"}),
        ("account_blank", {**base, "account": "   "}),
        ("account_long", {**base, "account": "a" * 129}),
        ("account_type", {**base, "account": 5}),
        ("workspace_type", {**base, "workspace": 5}),
        ("origin_type", {**base, "origin": 5}),
        ("headless_text", {**base, "headless": "yes"}),
        ("headless_int", {**base, "headless": 1}),
        ("orders_no_origin", {k: v for k, v in base.items() if k != "origin"}),
        ("orders_bad_origin_localhost", {**base, "origin": "http://localhost:8123"}),
        ("orders_bad_origin_path", {**base, "origin": "http://127.0.0.1:8123/path"}),
        ("orders_bad_origin_query", {**base, "origin": "http://127.0.0.1:8123?x=1"}),
        ("orders_bad_origin_creds", {**base, "origin": "http://u:p@127.0.0.1:8123"}),
        ("orders_bad_origin_no_port", {**base, "origin": "http://127.0.0.1"}),
        (
            "goal_on_candidates",
            {
                "v": 1,
                "purpose": "learn",
                "command": "candidates",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
                "goal": "x",
            },
        ),
        (
            "slots_on_candidates",
            {
                "v": 1,
                "purpose": "learn",
                "command": "candidates",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
                "slots": {},
            },
        ),
        ("capture_no_goal", {k: v for k, v in base.items() if k != "goal"}),
        ("capture_blank_goal", {**base, "goal": "   "}),
        ("capture_long_goal", {**base, "goal": "g" * 4097}),
        ("capture_no_slots", {k: v for k, v in base.items() if k != "slots"}),
        ("capture_slots_type", {**base, "slots": ["query"]}),
        ("capture_slot_keys", {**base, "slots": {"other": "41"}}),
        ("capture_slot_value_type", {**base, "slots": {"query": 41}}),
        ("capture_slot_extra", {**base, "slots": {"query": "41", "extra": "x"}}),
        (
            "digest_blank",
            {
                "v": 1,
                "purpose": "learn",
                "command": "test",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
                "digest": " ",
            },
        ),
        (
            "digest_long",
            {
                "v": 1,
                "purpose": "learn",
                "command": "test",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
                "digest": "a" * 513,
            },
        ),
        (
            "test_no_digest",
            {
                "v": 1,
                "purpose": "learn",
                "command": "test",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
            },
        ),
        (
            "approve_no_digest",
            {
                "v": 1,
                "purpose": "learn",
                "command": "approve",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
            },
        ),
        (
            "disable_no_name",
            {
                "v": 1,
                "purpose": "learn",
                "command": "disable",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
            },
        ),
        (
            "rollback_no_name",
            {
                "v": 1,
                "purpose": "learn",
                "command": "rollback",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
            },
        ),
        (
            "reconcile_no_id",
            {
                "v": 1,
                "purpose": "learn",
                "command": "reconcile",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
            },
        ),
        (
            "withdraw_no_session",
            {
                "v": 1,
                "purpose": "learn",
                "command": "withdraw",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
            },
        ),
        (
            "reason_blank",
            {
                "v": 1,
                "purpose": "learn",
                "command": "disable",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
                "name": "orders.learned_search",
                "reason": " ",
            },
        ),
        (
            "reason_type",
            {
                "v": 1,
                "purpose": "learn",
                "command": "disable",
                "profile": "orders",
                "origin": "http://127.0.0.1:8123",
                "name": "orders.learned_search",
                "reason": 5,
            },
        ),
        (
            "workspace_missing",
            {"v": 1, "purpose": "learn", "command": "candidates", "profile": "workspace"},
        ),
        (
            "workspace_empty",
            {
                "v": 1,
                "purpose": "learn",
                "command": "candidates",
                "profile": "workspace",
                "workspace": "",
            },
        ),
    ]
    for label, payload in bad_mutations:
        expect_reject(payload, label)
    # Strict JSON duplicate keys are rejected.
    raw_duplicate = (
        '{"v":1,"purpose":"learn","purpose":"learn","command":"candidates",'
        '"profile":"orders","origin":"http://127.0.0.1:8123"}'
    )
    expect_reject(raw_duplicate, "duplicate_json_key")


class _FakeHostBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, Any]]] = []
        self.notifications: list[tuple[str, Mapping[str, Any]]] = []
        self.answer_mutator: Callable[[Mapping[str, Any]], Any] | None = None
        self.raise_error: Exception | None = None

    def call(
        self,
        kind: str,
        body: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> Any:
        del timeout_s
        self.calls.append((kind, dict(body)))
        if self.raise_error is not None:
            raise self.raise_error
        answer: dict[str, Any] = {
            "ok": True,
            "nonce_sha256": body["nonce_sha256"],
            "prompt_id": body["prompt_id"],
            "display_sha256": body["display_sha256"],
            "epoch": 0,
            "expired": False,
            "invalidated": False,
            "approved": True,
        }
        if self.answer_mutator is not None:
            return self.answer_mutator(answer)
        return answer

    def notify(self, kind: str, body: Mapping[str, Any]) -> None:
        self.notifications.append((kind, dict(body)))


def test_worker_mac_learning_operator_fake_host_approval_binding(tmp_path: Path) -> None:
    paths: OperatorPaths = resolve_operator_paths(tmp_path / "state")
    workspace = str(tmp_path / "DeskAgentWorkspace")
    intent = parse_learning_intent(
        {
            "v": 1,
            "purpose": "learn",
            "command": "candidates",
            "profile": "workspace",
            "account": "mac-worker-account",
            "workspace": workspace,
            "headless": True,
        }
    )
    bridge = _FakeHostBridge()
    events: list[tuple[str, Mapping[str, Any]]] = []

    def notify(kind: str, body: Mapping[str, Any]) -> None:
        events.append((kind, dict(body)))

    operator = WorkerMacLearningOperator(
        paths=paths,
        intent=intent,
        bridge=bridge,
        notify=notify,
    )
    try:
        assert operator.intent is intent
        assert operator.spec.id == "workspace"
        assert operator.context.task_profile == "workspace.draft"
        assert operator.context.account == "mac-worker-account"
        assert operator.context.workspace == workspace
        consent = operator.begin_capture("workspace.draft")
        assert consent is not None and consent.channel == "mac-native-host"
        assert bridge.calls
        kind, body = bridge.calls[-1]
        assert kind == "approve"
        display = cast(Mapping[str, Any], body["display"])
        assert display["operation"] == "learn.capture"
        assert display["account"] == "mac-worker-account"
        assert display["target"] == "workspace.draft"
        resolved = cast(Mapping[str, Any], display["resolved_values"])
        assert resolved["scope_hash"] == scope_hash(operator.scope)
        assert resolved["profile"] == "workspace.draft"
        assert body["display_sha256"]
        assert body["nonce_sha256"] and body["prompt_id"]

        scope = operator.scope
        promotion = PromotionReview(
            digest="a" * 64,
            review_digest="b" * 64,
            scope_hash=scope_hash(scope),
            app="workspace",
            name="workspace.learned_draft",
            version=1,
            account=scope.account,
            base_active_digest=None,
            readable_changes=(
                {
                    "step": 1,
                    "op": "invoke",
                    "anchor": "create_draft",
                    "bind": {"dest": "dest", "body": "body"},
                    "check": "content",
                    "effect": "draft",
                },
            ),
            bound_variables=({"name": "dest", "type": "text"},),
            allowed_effects=("draft", "read"),
            provenance={"source_task_count": 3, "trace_count": 3},
            lint={"schema": [], "capability": [], "fingerprint": [], "taint": []},
            tests={"ok": True, "positives_passed": 10, "negatives_passed": 5, "dry_passed": 5},
            time_saved_per_task_ns=0,
            display_text="Approve reviewed learned skill?\nSkill: workspace.learned_draft v1\n",
        )
        rollback_review = RollbackReview(
            scope_hash=scope_hash(scope),
            app="workspace",
            name="workspace.learned_draft",
            current_digest="c" * 64,
            candidates=(
                {
                    "digest": "d" * 64,
                    "version": 1,
                    "compatible": True,
                    "review_ref": "learning:test",
                },
            ),
            selected_digest="d" * 64,
            reason=None,
            review_digest="e" * 64,
            display_text="Rollback learned skill workspace.learned_draft?\n",
        )
        promotion_approval = operator.request_promotion(promotion)
        assert promotion_approval is not None
        assert promotion_approval.channel == "mac-native-host"
        approve_call = bridge.calls[-1][1]
        approve_display = cast(Mapping[str, Any], approve_call["display"])
        assert approve_display["operation"] == "learn.approve"
        assert approve_display["account"] == "mac-worker-account"
        assert approve_display["target"] == "workspace.learned_draft"
        assert cast(Mapping[str, Any], approve_display["resolved_values"])["digest"] == "a" * 64
        rollback_approval = operator.request_rollback(rollback_review)
        assert rollback_approval is not None
        assert rollback_approval.channel == "mac-native-host"
        rollback_display = cast(Mapping[str, Any], bridge.calls[-1][1]["display"])
        assert rollback_display["operation"] == "learn.rollback"
        assert rollback_display["target"] == "workspace.learned_draft"

        # Worker displays flow through the signed host as learn_output events.
        code = run_worker_learning_command(operator, intent)
        assert code == EXIT_VERIFIED
        assert "no learning candidates" in operator.outputs
        assert any(item[0] == "event" and item[1].get("type") == "learn_output" for item in events)

        bad_answers: list[Callable[[Mapping[str, Any]], Any]] = [
            lambda answer: {**answer, "ok": False},
            lambda answer: {**answer, "nonce_sha256": "0" * 64},
            lambda answer: {**answer, "prompt_id": "other-prompt"},
            lambda answer: {**answer, "display_sha256": "0" * 64},
            lambda answer: {k: v for k, v in answer.items() if k != "display_sha256"},
            lambda answer: {**answer, "epoch": 1},
            lambda answer: {**answer, "epoch": True},
            lambda answer: {**answer, "epoch": "0"},
            lambda answer: {**answer, "expired": True},
            lambda answer: {**answer, "invalidated": True},
            lambda answer: {**answer, "expired": "no"},
            lambda answer: {**answer, "invalidated": 1},
            lambda answer: {**answer, "approved": False},
            lambda answer: {**answer, "approved": 1},
            lambda answer: {**answer, "approved": "true"},
            lambda _answer: None,
            lambda _answer: [],
        ]
        for mutator in bad_answers:
            bridge.answer_mutator = mutator
            assert operator.begin_capture("workspace.draft") is None
        bridge.answer_mutator = lambda answer: {**answer, "display_sha256": "0" * 64}
        assert operator.request_promotion(promotion) is None
        assert operator.request_rollback(rollback_review) is None
        bridge.answer_mutator = None
        bridge.raise_error = RuntimeError("host disconnected")
        assert operator.begin_capture("workspace.draft") is None
        assert operator.request_promotion(promotion) is None
        assert operator.request_rollback(rollback_review) is None
        bridge.raise_error = None
        assert operator.begin_capture("workspace.draft") is not None
    finally:
        operator.close()


def test_worker_mac_operator_rejects_missing_host_bridge(tmp_path: Path) -> None:
    paths = resolve_operator_paths(tmp_path / "state")
    intent = parse_learning_intent(
        {
            "v": 1,
            "purpose": "learn",
            "command": "candidates",
            "profile": "workspace",
            "workspace": str(tmp_path / "ws"),
        }
    )
    with pytest.raises(LearningPermissionError):
        WorkerMacLearningOperator(paths=paths, intent=intent, bridge=None)
    broken = WorkerMacLearningOperator(paths=paths, intent=intent, bridge=object())
    try:
        assert broken.begin_capture("workspace") is None
    finally:
        broken.close()


def _worker_env(home: Path, state: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(SRC_DIR),
        "HOME": str(home),
        "TMPDIR": str(home),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DESKAGENT_STATE_ROOT": str(state),
        "DESKAGENT_HOST_IN_FD": "0",
        "DESKAGENT_HOST_OUT_FD": "1",
        "DESKAGENT_CONTROL_FD": "2",
    }


def _control_frame(frame_type: bytes, payload: bytes) -> bytes:
    return frame_type + len(payload).to_bytes(4, "big") + payload


def _json_line(message: Mapping[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":"), sort_keys=True).encode("utf-8") + b"\n"


def _read_line(fd: int, timeout: float = 2.0) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    data = bytearray()
    while time.monotonic() < deadline:
        remaining = max(0.0, deadline - time.monotonic())
        ready, _, _ = select.select([fd], [], [], min(0.05, remaining))
        if not ready:
            continue
        try:
            chunk = os.read(fd, 1)
        except OSError:
            return None
        if not chunk:
            return None
        if not data:
            # The timeout covers waiting for a line; never drop one half read.
            deadline = time.monotonic() + 5.0
        data.extend(chunk)
        if chunk == b"\n":
            break
    if not data.endswith(b"\n"):
        return None
    parsed = json.loads(data.decode("utf-8"))
    return parsed if isinstance(parsed, dict) else None


def test_worker_entry_learning_intent_flow_over_anonymous_pipes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    state = tmp_path / "state"
    workspace = tmp_path / "ws"
    home.mkdir(mode=0o700)
    stdin_r, stdin_w = os.pipe()
    stdout_r, stdout_w = os.pipe()
    control_r, control_w = os.pipe()
    import subprocess

    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "packaging/macos/worker_entry.py")],
        stdin=stdin_r,
        stdout=stdout_w,
        stderr=control_r,
        env=_worker_env(home, state),
        close_fds=True,
    )
    os.close(stdin_r)
    os.close(stdout_w)
    os.close(control_r)
    try:
        nonce = b"L" * 32
        os.write(control_w, _control_frame(b"N", nonce))
        hello = _read_line(stdout_r)
        assert hello is not None and hello["kind"] == "hello"
        assert hello["body"]["nonce_sha256"] == hashlib.sha256(nonce).hexdigest()
        host_hello = _json_line(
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
                    "nonce_sha256": hashlib.sha256(nonce).hexdigest(),
                    "protocol": 1,
                },
            }
        )
        os.write(stdin_w, host_hello)

        def heartbeat(seq: int) -> None:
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

        heartbeat_seq = 0

        def send_intent(payload: Mapping[str, Any]) -> dict[str, Any]:
            nonlocal heartbeat_seq
            encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            os.write(control_w, _control_frame(b"I", encoded))
            deadline = time.monotonic() + 8.0
            messages: list[dict[str, Any]] = []
            loops = 0
            while time.monotonic() < deadline:
                loops += 1
                heartbeat_seq += 1
                if loops == 1 or loops % 2 == 0:
                    heartbeat(heartbeat_seq)
                line = _read_line(stdout_r, timeout=0.08)
                if line is None:
                    continue
                messages.append(line)
                body = line.get("body")
                if (
                    line.get("kind") == "event"
                    and isinstance(body, dict)
                    and body.get("type") == "learn_result"
                ):
                    return cast(dict[str, Any], body)
            raise AssertionError(f"no learn_result received; messages={messages!r}")

        first = send_intent(
            {
                "v": 1,
                "purpose": "learn",
                "command": "candidates",
                "profile": "workspace",
                "account": "mac-worker",
                "workspace": str(workspace),
                "headless": True,
            }
        )
        assert first["ok"] is True
        assert first["exit_code"] == EXIT_VERIFIED
        assert first["command"] == "candidates"
        assert any("no learning candidates" in line for line in first["outputs"])

        second = send_intent(
            {
                "v": 1,
                "purpose": "learn",
                "command": "bogus",
                "profile": "workspace",
                "workspace": str(workspace),
            }
        )
        assert second["ok"] is False
        assert second["exit_code"] == EXIT_BLOCKED
        assert "invalid" in second["reason"]

        os.write(control_w, _control_frame(b"S", b"shutdown"))
        deadline = time.monotonic() + 4.0
        ack: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            heartbeat_seq += 1
            heartbeat(heartbeat_seq)
            line = _read_line(stdout_r, timeout=0.1)
            if line is None:
                continue
            body = line.get("body")
            if (
                line.get("kind") == "event"
                and isinstance(body, dict)
                and body.get("type") == "priority_stop_ack"
            ):
                ack = body
                break
        assert ack is not None
        assert proc.wait(timeout=2.0) == 0
    finally:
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


# ---------------------------------------------------------------------------
# 5. Swift static contracts and wheel/resource smoke
# ---------------------------------------------------------------------------


def test_static_swift_learning_menu_dialogs_events_and_private_iframe() -> None:
    app_swift = (REPO_ROOT / "mac" / "DeskAgent" / "App.swift").read_text(encoding="utf-8")
    session_swift = (REPO_ROOT / "mac" / "DeskAgent" / "SessionController.swift").read_text(
        encoding="utf-8"
    )
    bridge_swift = (REPO_ROOT / "mac" / "DeskAgent" / "Bridge.swift").read_text(encoding="utf-8")
    approval_swift = (REPO_ROOT / "mac" / "DeskAgent" / "Approval.swift").read_text(
        encoding="utf-8"
    )

    for needle in (
        "Capture Learning Session…",
        "Review Learning Procedures…",
        "captureLearningMenuClicked",
        "reviewLearningMenuClicked",
        "presentCaptureLearningPrompt()",
        "presentLearningProceduresPrompt()",
        "captureLearningMenuItem?.isEnabled = sessionStarted && !stopLatched && (bridge?.isHandshakeComplete ?? false)",
        "reviewLearningMenuItem?.isEnabled = sessionStarted && !stopLatched && (bridge?.isHandshakeComplete ?? false)",
    ):
        assert needle in app_swift, needle
    assert (
        "print("
        not in app_swift.split("Capture Learning Session", 1)[1].split("Review Current Run", 1)[0]
    )

    for needle in (
        "Learning Capture Consent (Trusted AppKit)",
        "Review Learning Procedures",
        "func presentCaptureLearningPrompt()",
        "func presentLearningProceduresPrompt()",
        "NSWindow(",
        "NSStackView()",
        "NSSecureTextField(",
        "Send Capture Consent",
        "Send Learning Request",
        'keyEquivalent = ""',
        "bridge.sendTrustedIntent(intent)",
        '"purpose": "learn"',
        '"command": "capture"',
        '"candidates", "test", "approve", "disable", "rollback", "reconcile", "withdraw"',
        'if type == "learn_output"',
        'if type == "learn_result"',
        "lastLearnLines",
        "lastLearnExit",
        "Learning capture is off by default; no learning session is active.",
        "learningGoalField: NSSecureTextField",
        "learningBodyField: NSSecureTextField",
        "learningQueryField: NSSecureTextField",
        "No web or file approval path exists.",
    ):
        assert needle in session_swift, needle
    for text, label in (
        (app_swift, "App.swift"),
        (session_swift, "SessionController.swift"),
        (bridge_swift, "Bridge.swift"),
        (approval_swift, "Approval.swift"),
    ):
        assert "NSLog(" not in text, label
        assert "WKWebView" not in text and "WebKit" not in text, label
    assert "print(" not in session_swift
    assert "print(" not in approval_swift

    for needle in (
        "static let controlFrameIntent: UInt8 = 0x49",
        "maxControlIntentBytes = 8192",
        "func sendTrustedIntent(_ intent: [String: Any]) throws",
        "writeControlFrame(type: DeskAgentHostConstants.controlFrameIntent, payload: data)",
        "guard isHandshakeComplete else",
        "stopped || shuttingDown || fenced",
        "guard data.count <= DeskAgentHostConstants.maxControlIntentBytes",
        "guard payload.count <= 8192 else",
    ):
        assert needle in bridge_swift, needle

    worker_entry = (REPO_ROOT / "packaging" / "macos" / "worker_entry.py").read_text(
        encoding="utf-8"
    )
    for needle in (
        "def _is_learning_intent",
        "def _run_learning_thread",
        "parse_learning_intent(payload)",
        "WorkerMacLearningOperator(",
        "run_worker_learning_command(operator, intent)",
        '"type": "learn_result"',
        "coordinator.publish(operator)",
        "if coordinator.fenced or stop_event.is_set()",
    ):
        assert needle in worker_entry, needle


def test_wheel_force_includes_required_resources_for_imports() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    force_include = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    required_sources = {
        "prompts/v1.txt",
        "profiles/base.json",
        "profiles/desktop.json",
        "profiles/orders.json",
        "profiles/tools.json",
        "examples/orders.json",
        "examples/workspace.json",
        "skills/builtin/orders.search/map.json",
        "skills/builtin/orders.search/rules.json",
        "skills/builtin/orders.search/skill.json",
        "skills/builtin/orders.search/fixtures.json",
        "skills/builtin/workspace.create_draft/map.json",
        "skills/builtin/workspace.create_draft/rules.json",
        "skills/builtin/workspace.create_draft/skill.json",
        "skills/builtin/workspace.create_draft/fixtures.json",
    }
    assert required_sources <= set(force_include)
    for source, target in force_include.items():
        assert (REPO_ROOT / source).is_file(), source
        assert target.startswith("deskagent/_resources/"), target
    wheel_smoke = (REPO_ROOT / "tests" / "integration" / "wheel_smoke.py").read_text(
        encoding="utf-8"
    )
    assert "playwright" in wheel_smoke and "sys.modules" in wheel_smoke
    assert "register_commands" in wheel_smoke
    assert "DisposableReplayBackend" in wheel_smoke
    # Imports and parser construction load no eager Playwright and create no
    # state or other filesystem side effects outside the checkout.
