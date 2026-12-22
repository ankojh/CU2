"""Ticket 10 boundary tests for reviewed skill execution.

Focused, independent integration coverage beyond ``tests/unit/test_knowledge.py``:
wrong read-back targets, revocation during approval, stale/in-flight pointer
changes, uncertain outcomes/reconciliation and compatibility with the concrete
ticket 06/07 registries and readers.  Every test is offline and uses disposable
temporary directories, deterministic clocks and synthetic data.
"""

from __future__ import annotations

import datetime
import json
import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, cast

from deskagent.contracts import (
    Check,
    CheckOp,
    ErrorCode,
    FakeClock,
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
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
    resolve_intent,
)
from deskagent.drivers.browser import (
    BrowserRegistry,
    OrdersReader,
    ReadContext,
    load_orders_profile,
)
from deskagent.drivers.tools import (
    Toolkit,
    ToolReadContext,
    Workspace,
    WorkspaceDescriptor,
    WorkspaceReader,
    load_tools_profile,
)
from deskagent.knowledge import (
    BundleStatus,
    ExplicitSkillCommand,
    Grant,
    KnowledgeRegistry,
    LoadedBundle,
    RunStatus,
    SkillExecutor,
    SkillRuntimeContext,
    compile_templates,
    local_operator,
    parse_map,
    parse_skill,
)
from deskagent.knowledge.compile import SkillRunResult, StepReceipt
from deskagent.safety import (
    Approval,
    PermitAuthority,
    StopController,
)

NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
RUN_ID = "33333333-3333-4333-9333-333333333333"

_SELECT_MAP: dict[str, Any] = {
    "v": 1,
    "app": "orders",
    "fingerprint": {
        "profile_version": "orders.search@1",
        "origin": "$scope_origin",
        "bundle_id": None,
        "account_scope": "$scope",
        "locale": "en-US",
        "app_build": None,
        "required_anchors": ["select_order"],
    },
    "screens": [
        {
            "id": "orders.list",
            "entry": True,
            "anchors": [
                {
                    "id": "select_order",
                    "role": None,
                    "name": None,
                    "ancestor": None,
                    "operation": "orders.select",
                    "params": ["record"],
                }
            ],
            "allowed_transitions": [],
            "destinations": {},
        }
    ],
    "checks": {
        "selected": {
            "kind": "reader",
            "fact": None,
            "op": "exists",
            "value": None,
            "slot": None,
            "anchor": None,
            "state": None,
            "reader": "orders_reader",
            "subject": "orders:selection",
            "field": "selected",
        }
    },
}

_SELECT_SKILL: dict[str, Any] = {
    "v": 1,
    "name": "orders.select_order",
    "version": 1,
    "entry": "orders.list",
    "inputs": {"record": "text"},
    "steps": [
        {
            "op": "invoke",
            "anchor": "select_order",
            "bind": {"record": "record"},
            "check": "selected",
        }
    ],
    "post": ["selected"],
    "on_failure": "stop_refresh",
}


# ---------------------------------------------------------------------------
# Shared fixtures and fakes
# ---------------------------------------------------------------------------


def _scope(
    tmp_path: Path,
    *,
    account: str = "tenant-orders",
    origins: tuple[str, ...] = ("http://127.0.0.1:18765",),
    roots: tuple[str, ...] = (),
) -> Scope:
    del tmp_path
    return Scope(
        v=1,
        id=new_uuid4(),
        account=account,
        roots=list(roots),
        origins=list(origins),
        windows=[],
        policy_rev=1,
    )


def _slot(value: str | int | bool, *, kind: str = "text", origin: str = "user") -> Slot:
    return Slot(kind=SlotKind(kind), value=value, origin=origin)  # type: ignore[arg-type]


def _task(
    scope: Scope,
    *,
    profile: str,
    slots: Mapping[str, Slot],
    checks: list[Check],
    allow: tuple[str, ...],
    deadline_ms: int = 15_000,
) -> Task:
    return Task(
        v=1,
        id=new_uuid4(),
        profile=profile,
        goal="Ticket 10 boundary test",
        scope_id=scope.id,
        slots=dict(slots),
        checks=checks,
        allow=list(allow),
        deadline_ms=deadline_ms,
    )


def _orders_task(scope: Scope, query: str = "synthetic-query") -> Task:
    return _task(
        scope,
        profile="orders.search",
        slots={"query": _slot(query)},
        checks=[
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=("orders.search", "orders.select"),
    )


def _select_task(scope: Scope) -> Task:
    return _task(
        scope,
        profile="orders.search",
        slots={"record": _slot("synthetic-record")},
        checks=[
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
                expected_slot=None,
            )
        ],
        allow=("orders.select",),
    )


def _workspace_task(
    scope: Scope,
    *,
    dest: str = "drafts/note.txt",
    body: str = "synthetic body\n",
) -> Task:
    return _task(
        scope,
        profile="workspace.draft",
        slots={
            "dest": _slot(dest, origin="user"),
            "body": _slot(body, origin="trusted_read"),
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
        allow=("workspace.create_draft", "workspace.read_text"),
    )


def _contract_registry(kind: str = "orders") -> FakeRegistry:
    registry = FakeRegistry()
    if kind == "orders":
        registry.register_reader(
            "orders_reader", fields=("selected", "record_id", "tenant", "confirmed")
        )
        registry.register_reader(
            "orders_search_reader", fields=("query", "result_ids", "result_id")
        )
        registry.register_operation("orders.select", params=("record",))
    else:
        registry.register_reader(
            "workspace_reader", fields=("content", "exists", "sha256", "reported")
        )
        registry.register_operation("workspace.create_draft", params=("dest", "body"))
    return registry


def _registry(tmp_path: Path) -> KnowledgeRegistry:
    return KnowledgeRegistry(tmp_path / "data", clock=lambda: NOW)


def _prepare_workspace(base: Path) -> tuple[Path, WorkspaceDescriptor]:
    root = base / "workspace"
    (root / "drafts").mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    os.chmod(root / "drafts", 0o700)
    return root, WorkspaceDescriptor(id="ws1", root=root, draft_dir="drafts")


def _install_builtin(
    tmp_path: Path,
    scope: Scope,
    name: str,
    *,
    contract_registry: Any | None = None,
) -> tuple[KnowledgeRegistry, LoadedBundle]:
    registry = _registry(tmp_path)
    loaded = registry.install_builtin(
        name,
        scope=scope,
        operator=local_operator(),
        activate=True,
        contract_registry=contract_registry,
    )
    return registry, loaded


def _install_select_bundle(
    tmp_path: Path, scope: Scope
) -> tuple[KnowledgeRegistry, LoadedBundle, FakeRegistry]:
    contract = _contract_registry("orders")
    registry = _registry(tmp_path)
    operator = local_operator()
    installed = registry.install_bundle(
        parse_map(json.dumps(_SELECT_MAP)),
        (),
        parse_skill(json.dumps(_SELECT_SKILL)),
        scope=scope,
        operator=operator,
        review_ref="review:test:select",
        contract_registry=contract,
    )
    activated = registry.activate(installed.digest, scope=scope, operator=operator)
    return registry, activated, contract


def _orders_runtime(
    scope: Scope,
    *,
    grant: Grant | None = None,
    grant_provider: Callable[[Task, Observation | None, Any], Grant | None] | None = None,
) -> SkillRuntimeContext:
    return SkillRuntimeContext(
        scope=scope,
        profile_version="orders.search@1",
        locale="en-US",
        origin=scope.origins[0] if scope.origins else "http://127.0.0.1:18765",
        bundle_id=None,
        app_build=None,
        account_scope=None,
        screen=None,
        trusted_facts={},
        grant=grant if grant is not None else Grant(profile="orders.search"),
        now_utc=lambda: NOW,
        grant_provider=grant_provider,
    )


def _workspace_runtime(scope: Scope) -> SkillRuntimeContext:
    return SkillRuntimeContext(
        scope=scope,
        profile_version="workspace.draft@1",
        locale="en-US",
        origin=None,
        bundle_id="deskagent.workspace.fixture",
        app_build=None,
        account_scope=None,
        screen=None,
        trusted_facts={},
        grant=Grant(profile="workspace.draft"),
        now_utc=lambda: NOW,
    )


class OrdersDriver:
    """Fake browser-lane driver matching the reviewed orders fixture."""

    def __init__(
        self,
        scope: Scope,
        clock: FakeClock,
        *,
        registry: FakeRegistry | None = None,
    ) -> None:
        self.scope = scope
        self.clock = clock
        self.registry = registry or _contract_registry("orders")
        self.observe_calls = 0
        self.resolve_calls = 0
        self.dispatch_calls = 0
        self.read_calls = 0
        self.sent: list[Intent] = []
        self.reads: list[Check] = []
        self.hook: Callable[[OrdersDriver, Intent, int], None] | None = None
        self.wrong_check_id = False
        self.fail_fields: set[str] = set()
        self.screen = "orders.list"
        self.filter_matches = False
        self.results_loaded = False
        self.revision = 0

    async def resolve(self, step: Any, obs: Observation, task: Task) -> Intent:
        self.resolve_calls += 1
        return resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=0,
            action_id=new_uuid4(),
            deadline_ns=self.clock.now_ns() + task.deadline_ms * 1_000_000,
            frame=None,
        )

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del scope, deadline
        self.observe_calls += 1
        self.revision += 1
        nodes = [
            Node(
                ref=f"q{self.revision}",
                role="textbox",
                label="Search orders",
                enabled=True,
                visible=True,
                bounds=None,
                actions=["fill", "press"],
            ),
            Node(
                ref=f"s{self.revision}",
                role="button",
                label="Search",
                enabled=True,
                visible=True,
                bounds=None,
                actions=["click"],
            ),
        ]
        return Observation(
            v=1,
            id=f"o{self.observe_calls}",
            run_id=RUN_ID,
            lane=Lane.BROWSER,
            scope_id=self.scope.id,
            surface="orders",
            revision=self.revision,
            observed_ns=self.clock.now_ns(),
            nodes=nodes,
            facts={
                "screen": self.screen,
                "filter_matches": self.filter_matches,
                "results_loaded": self.results_loaded,
            },
            frame_id=None,
        )

    async def dispatch(self, intent: Intent, permit: object) -> Result:
        del permit
        self.dispatch_calls += 1
        self.sent.append(intent)
        if intent.op.value == "fill":
            self.filter_matches = True
        elif intent.op.value == "click":
            self.results_loaded = True
            self.screen = "orders.list"
        if self.hook is not None:
            self.hook(self, intent, self.dispatch_calls)
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=(ResultEffect.CONFIRMED if intent.op.value == "invoke" else ResultEffect.NONE),
            evidence_ref=None,
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        self.read_calls += 1
        self.reads.append(check)
        passed = check.field not in self.fail_fields
        if self.wrong_check_id:
            wrong_field = "record_id" if check.field != "record_id" else "selected"
            check_id = f"{check.reader}.{wrong_field}"
        else:
            check_id = f"{check.reader}.{check.field}"
        return Verdict(
            state=VerdictState.PASS if passed else VerdictState.FAIL,
            check_id=check_id,
            evidence_ref="orders:selection:verified" if passed else None,
            observed_ns=self.clock.now_ns(),
        )

    async def close(self) -> None:
        return None


class WorkspaceDriver:
    """Fake tool-lane driver that performs real disposable draft writes."""

    def __init__(
        self,
        scope: Scope,
        clock: FakeClock,
        descriptor: WorkspaceDescriptor,
        *,
        registry: FakeRegistry | None = None,
    ) -> None:
        self.scope = scope
        self.clock = clock
        self.descriptor = descriptor
        self.registry = registry or _contract_registry("workspace")
        self.task: Task | None = None
        self.observe_calls = 0
        self.dispatch_calls = 0
        self.read_calls = 0
        self.reads: list[Check] = []
        self.fail_reads = False
        self.wrong_action_id = False
        self.raise_dispatch = False
        self.revision = 0

    async def resolve(self, step: Any, obs: Observation, task: Task) -> Intent:
        self.task = task
        return resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=0,
            action_id=new_uuid4(),
            deadline_ns=self.clock.now_ns() + task.deadline_ms * 1_000_000,
            frame=None,
        )

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del scope, deadline
        self.observe_calls += 1
        self.revision += 1
        return Observation(
            v=1,
            id=f"w{self.observe_calls}",
            run_id=RUN_ID,
            lane=Lane.TOOL,
            scope_id=self.scope.id,
            surface="tools",
            revision=self.revision,
            observed_ns=self.clock.now_ns(),
            nodes=[],
            facts={"screen": "workspace.draft", "state": "ready"},
            frame_id=None,
        )

    async def dispatch(self, intent: Intent, permit: object) -> Result:
        del permit
        self.dispatch_calls += 1
        with Workspace(self.descriptor) as workspace:
            workspace.create_draft(str(intent.bindings["dest"]), str(intent.bindings["body"]))
        if self.raise_dispatch:
            raise RuntimeError("synthetic dispatch failure after write")
        if self.wrong_action_id:
            return Result(
                action_id=new_uuid4(),
                status=ResultStatus.OK,
                code=ErrorCode.OK,
                effect=ResultEffect.CONFIRMED,
                evidence_ref="workspace:draft:verified",
            )
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.CONFIRMED,
            evidence_ref="workspace:draft:verified",
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        self.read_calls += 1
        self.reads.append(check)
        if self.fail_reads:
            return Verdict(
                state=VerdictState.FAIL,
                check_id=f"{check.reader}.{check.field}",
                evidence_ref=None,
                observed_ns=self.clock.now_ns(),
            )
        dest = (
            str(self.task.slots["dest"].value)
            if self.task is not None and "dest" in self.task.slots
            else ""
        )
        with Workspace(self.descriptor) as workspace:
            if check.field == "exists":
                probe = workspace.probe(dest)
                passed = probe.exists and probe.regular
            elif check.field == "content":
                try:
                    actual = workspace.read_text(dest).text
                except Exception:
                    actual = None
                expected = (
                    self.task.slots[check.expected_slot].value
                    if self.task is not None and check.expected_slot is not None
                    else None
                )
                passed = actual is not None and actual == expected
            else:
                passed = False
        return Verdict(
            state=VerdictState.PASS if passed else VerdictState.FAIL,
            check_id=f"{check.reader}.{check.field}",
            evidence_ref="workspace:draft:verified" if passed else None,
            observed_ns=self.clock.now_ns(),
        )

    async def close(self) -> None:
        return None


class _SelectionSession:
    """Minimal stand-in for the browser session's trusted persisted read call."""

    def __init__(self, status: int, payload: Mapping[str, Any]) -> None:
        self.status = status
        self.payload = dict(payload)

    async def trusted_get_json(
        self, path: str, *, timeout_ms: int = 0
    ) -> tuple[int, dict[str, Any]]:
        del timeout_ms
        assert path == "/api/selection"
        return self.status, dict(self.payload)


def _command(task: Task, scope: Scope, name: str) -> ExplicitSkillCommand:
    return ExplicitSkillCommand(task_id=task.id, scope_id=scope.id, skill_name=name)


# ---------------------------------------------------------------------------
# Wrong read-back target
# ---------------------------------------------------------------------------


async def test_verdict_for_wrong_read_back_target_is_rejected(tmp_path: Path) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path, scope, "orders.search")
    task = _orders_task(scope)
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)
    driver.wrong_check_id = True
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    try:
        result = await executor.run(task, command=_command(task, scope, "orders.search"))
        assert result.status == RunStatus.QUARANTINED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == "unexpected_postcondition"
        assert result.planner_fallback_allowed is False
        assert [receipt.state for receipt in result.receipts] == ["VERIFIED", "BLOCKED"]
        assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
    finally:
        registry.close()


async def test_final_task_checks_are_never_replaced_by_skill_post_checks(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path, scope, "orders.search")
    task = _task(
        scope,
        profile="orders.search",
        slots={"query": _slot("synthetic-query")},
        checks=[
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="selected",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
            Check(
                reader="orders_reader",
                subject="orders:selection",
                field="confirmed",
                op=CheckOp.EXISTS,
                expected_slot=None,
            ),
        ],
        allow=("orders.search", "orders.select"),
    )
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)
    driver.fail_fields.add("confirmed")
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    try:
        result = await executor.run(task, command=_command(task, scope, "orders.search"))
        assert result.status == RunStatus.QUARANTINED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == "unexpected_postcondition"
        assert [receipt.state for receipt in result.receipts] == ["VERIFIED", "BLOCKED"]
        assert driver.dispatch_calls == 2
        assert "confirmed" in {check.field for check in driver.reads}
        assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
    finally:
        registry.close()


# ---------------------------------------------------------------------------
# Revocation during approval
# ---------------------------------------------------------------------------


async def test_grant_revocation_during_approval_blocks_dispatch(tmp_path: Path) -> None:
    scope = _scope(tmp_path)
    registry, _bundle, contract = _install_select_bundle(tmp_path, scope)
    task = _select_task(scope)
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock, registry=contract)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    state = {"revoked": False}

    def grant_provider(*_args: Any) -> Grant:
        return Grant(
            profile="orders.search",
            allowed_operations=frozenset({"orders.select"}),
            revoked=state["revoked"],
        )

    def approve_then_revoke(intent: Intent, decision: Any) -> Approval | None:
        prompt = authority.begin_approval(intent, decision=decision)
        state["revoked"] = True
        return authority.confirm_approval(prompt, approved=True)

    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(
            scope,
            grant=Grant(
                profile="orders.search",
                allowed_operations=frozenset({"orders.select"}),
            ),
            grant_provider=grant_provider,
        ),
        driver=driver,
        contract_registry=contract,
        controller=controller,
        clock=clock,
        authority=authority,
        approval_provider=approve_then_revoke,
    )
    try:
        result = await executor.run(task, command=_command(task, scope, "orders.select_order"))
        assert result.status == RunStatus.REFUSED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == "grant_revoked"
        assert driver.dispatch_calls == 0
    finally:
        registry.close()


async def test_bundle_quarantine_during_approval_blocks_dispatch(tmp_path: Path) -> None:
    scope = _scope(tmp_path)
    registry, bundle, contract = _install_select_bundle(tmp_path, scope)
    task = _select_task(scope)
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock, registry=contract)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)

    def approve_then_quarantine(intent: Intent, decision: Any) -> Approval | None:
        prompt = authority.begin_approval(intent, decision=decision)
        registry.quarantine(
            bundle.digest,
            scope=scope,
            reason="operator_hold",
            capability=local_operator(),
        )
        return authority.confirm_approval(prompt, approved=True)

    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(
            scope,
            grant=Grant(
                profile="orders.search",
                allowed_operations=frozenset({"orders.select"}),
            ),
        ),
        driver=driver,
        contract_registry=contract,
        controller=controller,
        clock=clock,
        authority=authority,
        approval_provider=approve_then_quarantine,
    )
    try:
        result = await executor.run(task, command=_command(task, scope, "orders.select_order"))
        assert result.status in (RunStatus.DISABLED, RunStatus.QUARANTINED), result.diagnostic
        assert driver.dispatch_calls == 0
        assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
    finally:
        registry.close()


# ---------------------------------------------------------------------------
# Stale digest / in-flight quarantine
# ---------------------------------------------------------------------------


async def test_stale_active_pointer_and_in_flight_quarantine_block_next_step(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path / "stale")
    registry, v1 = _install_builtin(tmp_path / "stale", scope, "orders.search")
    operator = local_operator()
    v2 = registry.install_bundle(
        v1.map,
        v1.rules,
        v1.skill.model_copy(update={"version": 2}),
        scope=scope,
        operator=operator,
        review_ref="review:test:v2",
        prior_digest=v1.digest,
        contract_registry=_contract_registry("orders"),
    )
    task = _orders_task(scope)
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)

    def activate_v2(*_args: Any) -> None:
        registry.activate(v2.digest, scope=scope, operator=operator)

    driver.hook = activate_v2
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    try:
        result = await executor.run(task, command=_command(task, scope, "orders.search"))
        assert result.status == RunStatus.DISABLED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == "version_disabled_or_revoked"
        assert result.digest == v1.digest
        assert result.dispatched == 1
        assert driver.dispatch_calls == 1
        assert [receipt.state for receipt in result.receipts] == ["VERIFIED"]
        assert result.planner_fallback_allowed is False
        assert registry.status(v1.digest, scope) == BundleStatus.SUPERSEDED
        assert registry.status(v2.digest, scope) == BundleStatus.ACTIVE
    finally:
        registry.close()

    scope2 = _scope(tmp_path / "quarantine")
    registry2, bundle2 = _install_builtin(tmp_path / "quarantine", scope2, "orders.search")
    task2 = _orders_task(scope2)
    clock2 = FakeClock(5_000_000_000)
    driver2 = OrdersDriver(scope2, clock2)

    def quarantine_mid_run(*_args: Any) -> None:
        registry2.quarantine(
            bundle2.digest,
            scope=scope2,
            reason="operator_hold",
            capability=registry2.new_runtime_guard(scope2),
        )

    driver2.hook = quarantine_mid_run
    executor2 = SkillExecutor(
        registry2,
        runtime=_orders_runtime(scope2),
        driver=driver2,
        contract_registry=driver2.registry,
        controller=StopController(clock=clock2),
        clock=clock2,
    )
    try:
        result2 = await executor2.run(task2, command=_command(task2, scope2, "orders.search"))
        assert result2.status == RunStatus.QUARANTINED, result2.diagnostic
        assert result2.diagnostic is not None
        assert result2.diagnostic.reason == "version_quarantined"
        assert result2.reconciliation_required is True
        assert result2.planner_fallback_allowed is False
        assert driver2.dispatch_calls == 1
        assert [receipt.state for receipt in result2.receipts] == ["VERIFIED"]
        assert registry2.status(bundle2.digest, scope2) == BundleStatus.QUARANTINED
    finally:
        registry2.close()


# ---------------------------------------------------------------------------
# Uncertain outcomes and reconciliation
# ---------------------------------------------------------------------------


async def test_reconcile_fails_closed_and_preserves_quarantine(tmp_path: Path) -> None:
    root, descriptor = _prepare_workspace(tmp_path)
    scope = _scope(tmp_path, roots=(str(root),), origins=())
    registry, bundle = _install_builtin(
        tmp_path,
        scope,
        "workspace.create_draft",
        contract_registry=_contract_registry("workspace"),
    )
    task = _workspace_task(scope)
    clock = FakeClock(5_000_000_000)
    controller = StopController(clock=clock)
    driver = WorkspaceDriver(scope, clock, descriptor)
    driver.fail_reads = True
    executor = SkillExecutor(
        registry,
        runtime=_workspace_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=controller,
        clock=clock,
    )
    try:
        result = await executor.run(task, command=_command(task, scope, "workspace.create_draft"))
        assert result.status == RunStatus.QUARANTINED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == "unexpected_postcondition"
        assert result.reconciliation_required is True
        assert result.planner_fallback_allowed is False
        receipts_before = result.receipts

        missing = await executor.reconcile(result)
        assert missing.confirmed is False
        assert missing.result.reconciliation_required is True
        assert missing.result.planner_fallback_allowed is False
        assert missing.result.receipts == receipts_before

        def raising(_result: Any, _receipt: Any) -> bool:
            raise RuntimeError("reconciliation unavailable")

        failed = await executor.reconcile(result, reconciler=raising)
        assert failed.confirmed is False
        assert failed.result.reconciliation_required is True
        assert failed.result.planner_fallback_allowed is False
        assert failed.result.receipts == receipts_before

        async def async_reconcile(_result: SkillRunResult, _receipt: StepReceipt) -> bool:
            target = root / "drafts" / "note.txt"
            return target.is_file() and target.read_text(encoding="utf-8") == "synthetic body\n"

        confirmed = await executor.reconcile(result, reconciler=async_reconcile)
        assert confirmed.confirmed is True
        assert confirmed.result.reconciled is True
        assert confirmed.result.reconciliation_required is False
        assert confirmed.result.planner_fallback_allowed is True
        assert confirmed.result.status == RunStatus.QUARANTINED
        assert confirmed.result.receipts == receipts_before
        assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED

        clean = WorkspaceDriver(scope, clock, descriptor)
        executor2 = SkillExecutor(
            registry,
            runtime=_workspace_runtime(scope),
            driver=clean,
            contract_registry=clean.registry,
            controller=controller,
            clock=clock,
        )
        second = await executor2.run(task, command=_command(task, scope, "workspace.create_draft"))
        assert second.status == RunStatus.DISABLED
        assert clean.observe_calls == 0
        assert clean.dispatch_calls == 0
    finally:
        registry.close()


async def test_invalid_driver_result_and_dispatch_exception_quarantine_for_reconciliation(
    tmp_path: Path,
) -> None:
    root_a, descriptor_a = _prepare_workspace(tmp_path / "invalid")
    scope_a = _scope(tmp_path, roots=(str(root_a),), origins=())
    registry_a, bundle_a = _install_builtin(
        tmp_path / "invalid",
        scope_a,
        "workspace.create_draft",
        contract_registry=_contract_registry("workspace"),
    )
    task_a = _workspace_task(scope_a, dest="drafts/mismatch.txt", body="pending body\n")
    clock_a = FakeClock(5_000_000_000)
    driver_a = WorkspaceDriver(scope_a, clock_a, descriptor_a)
    driver_a.wrong_action_id = True
    executor_a = SkillExecutor(
        registry_a,
        runtime=_workspace_runtime(scope_a),
        driver=driver_a,
        contract_registry=driver_a.registry,
        controller=StopController(clock=clock_a),
        clock=clock_a,
    )
    try:
        result_a = await executor_a.run(
            task_a, command=_command(task_a, scope_a, "workspace.create_draft")
        )
        assert result_a.status == RunStatus.QUARANTINED, result_a.diagnostic
        assert result_a.diagnostic is not None
        assert result_a.diagnostic.reason == "invalid_driver_result"
        assert result_a.reconciliation_required is True
        assert result_a.planner_fallback_allowed is False
        assert driver_a.dispatch_calls == 1
        assert [receipt.state for receipt in result_a.receipts] == ["UNCERTAIN"]
        assert registry_a.status(bundle_a.digest, scope_a) == BundleStatus.QUARANTINED
        target_a = root_a / "drafts" / "mismatch.txt"
        assert target_a.read_text(encoding="utf-8") == "pending body\n"
        confirmed_a = await executor_a.reconcile(
            result_a,
            reconciler=lambda _result, _receipt: target_a.is_file(),
        )
        assert confirmed_a.confirmed is True
        assert confirmed_a.result.receipts == result_a.receipts
        assert target_a.read_text(encoding="utf-8") == "pending body\n"
    finally:
        registry_a.close()

    root_b, descriptor_b = _prepare_workspace(tmp_path / "exception")
    scope_b = _scope(tmp_path, roots=(str(root_b),), origins=())
    registry_b, bundle_b = _install_builtin(
        tmp_path / "exception",
        scope_b,
        "workspace.create_draft",
        contract_registry=_contract_registry("workspace"),
    )
    task_b = _workspace_task(scope_b, dest="drafts/exception.txt", body="exception body\n")
    clock_b = FakeClock(5_000_000_000)
    driver_b = WorkspaceDriver(scope_b, clock_b, descriptor_b)
    driver_b.raise_dispatch = True
    executor_b = SkillExecutor(
        registry_b,
        runtime=_workspace_runtime(scope_b),
        driver=driver_b,
        contract_registry=driver_b.registry,
        controller=StopController(clock=clock_b),
        clock=clock_b,
    )
    try:
        result_b = await executor_b.run(
            task_b, command=_command(task_b, scope_b, "workspace.create_draft")
        )
        assert result_b.status == RunStatus.QUARANTINED, result_b.diagnostic
        assert result_b.diagnostic is not None
        assert result_b.diagnostic.reason == "dispatch_exception"
        assert result_b.reconciliation_required is True
        assert result_b.planner_fallback_allowed is False
        assert driver_b.dispatch_calls == 1
        assert [receipt.state for receipt in result_b.receipts] == ["UNCERTAIN"]
        assert registry_b.status(bundle_b.digest, scope_b) == BundleStatus.QUARANTINED
        target_b = root_b / "drafts" / "exception.txt"
        assert target_b.read_text(encoding="utf-8") == "exception body\n"
        confirmed_b = await executor_b.reconcile(
            result_b,
            reconciler=lambda _result, _receipt: target_b.is_file(),
        )
        assert confirmed_b.confirmed is True
        assert confirmed_b.result.receipts == result_b.receipts
        assert target_b.read_text(encoding="utf-8") == "exception body\n"
    finally:
        registry_b.close()


# ---------------------------------------------------------------------------
# Compatibility with ticket 06/07 concrete profiles, registries and readers
# ---------------------------------------------------------------------------


async def test_workspace_builtin_checks_verified_by_concrete_07_workspace_reader(
    tmp_path: Path,
) -> None:
    root, descriptor = _prepare_workspace(tmp_path)
    scope = _scope(tmp_path, roots=(str(root),), origins=())
    profile = load_tools_profile().isolated_demo(workspaces=[descriptor])
    clock = FakeClock(5_000_000_000)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    toolkit = Toolkit(profile, controller=controller, authority=authority, clock=clock)
    registry = _registry(tmp_path)
    try:
        bundle = registry.install_builtin(
            "workspace.create_draft",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=toolkit.registry,
        )
        task = _workspace_task(scope)
        templates = compile_templates(bundle, task, contract_registry=toolkit.registry)
        final = templates[-1]
        assert final.final_task_checks == tuple(task.checks)

        with Workspace(descriptor) as workspace:
            workspace.create_draft("drafts/note.txt", "synthetic body\n")
        reader = WorkspaceReader()
        context = ToolReadContext(
            scope=scope,
            task=task,
            workspace=toolkit.workspaces["ws1"],
            clock_ns=clock.now_ns,
            subject_paths={"workspace:draft": "drafts/note.txt"},
        )
        deadline = clock.now_ns() + 5_000_000_000
        verdicts = [await reader.read(check, context, deadline) for check in final.after_checks]
        assert verdicts
        assert all(verdict.state == VerdictState.PASS for verdict in verdicts)

        # Mutating the actual draft target must fail the post-check read-back.
        target = root / "drafts" / "note.txt"
        target.write_text("tampered\n", encoding="utf-8")
        os.chmod(target, 0o600)
        content_check = next(
            check
            for check in final.after_checks
            if check.reader == "workspace_reader"
            and check.field == "content"
            and check.op == CheckOp.EQ
        )
        changed = await reader.read(content_check, context, deadline)
        assert changed.state == VerdictState.FAIL
        assert changed.evidence_ref is None
    finally:
        await toolkit.close()
        registry.close()


async def test_orders_builtin_contract_matches_concrete_06_orders_reader(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    browser_registry = BrowserRegistry(load_orders_profile())
    registry, bundle = _install_builtin(
        tmp_path, scope, "orders.search", contract_registry=browser_registry
    )
    try:
        task = _orders_task(scope)
        templates = compile_templates(bundle, task, contract_registry=browser_registry)
        final = templates[-1]
        reader_check = next(
            check
            for check in final.after_checks
            if check.reader == "orders_reader" and check.field == "selected"
        )
        assert reader_check.subject == "orders:selection"

        clock = FakeClock(5_000_000_000)
        deadline = clock.now_ns() + 1_000_000_000
        reader = OrdersReader()

        good_payload = {
            "selection": {
                "order_id": 7,
                "result_id": "7",
                "tenant": scope.account,
                "confirmed": True,
            }
        }
        good = ReadContext(
            scope=scope,
            task=task,
            origin="https://orders.fixture",
            session=cast(Any, _SelectionSession(200, good_payload)),
            expected_record_id=7,
            expected_tenant=scope.account,
            clock_ns=clock.now_ns,
        )
        verdict = await reader.read(reader_check, good, deadline)
        assert verdict.state == VerdictState.PASS
        assert verdict.evidence_ref == "orders:selection:7"

        wrong_tenant_payload = {
            "selection": {
                "order_id": 7,
                "result_id": "7",
                "tenant": "other-tenant",
                "confirmed": True,
            }
        }
        wrong_tenant = ReadContext(
            scope=scope,
            task=task,
            origin="https://orders.fixture",
            session=cast(Any, _SelectionSession(200, wrong_tenant_payload)),
            expected_record_id=7,
            expected_tenant=scope.account,
            clock_ns=clock.now_ns,
        )
        wrong_verdict = await reader.read(reader_check, wrong_tenant, deadline)
        assert wrong_verdict.state == VerdictState.FAIL
        assert wrong_verdict.evidence_ref is None

        unconfirmed_payload = {
            "selection": {
                "order_id": 7,
                "result_id": "7",
                "tenant": scope.account,
                "confirmed": False,
            }
        }
        unconfirmed = ReadContext(
            scope=scope,
            task=task,
            origin="https://orders.fixture",
            session=cast(Any, _SelectionSession(200, unconfirmed_payload)),
            expected_record_id=7,
            expected_tenant=scope.account,
            clock_ns=clock.now_ns,
        )
        unconfirmed_verdict = await reader.read(reader_check, unconfirmed, deadline)
        assert unconfirmed_verdict.state == VerdictState.FAIL

        expired = await reader.read(reader_check, good, clock.now_ns() - 1)
        assert expired.state == VerdictState.UNKNOWN
        assert expired.evidence_ref is None
    finally:
        registry.close()


async def test_workspace_skill_runs_with_concrete_07_toolkit_driver(tmp_path: Path) -> None:
    root, descriptor = _prepare_workspace(tmp_path)
    scope = _scope(tmp_path, roots=(str(root),), origins=())
    profile = load_tools_profile().isolated_demo(workspaces=[descriptor])
    clock = FakeClock(5_000_000_000)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    toolkit = Toolkit(profile, controller=controller, authority=authority, clock=clock)
    registry = _registry(tmp_path)
    try:
        bundle = registry.install_builtin(
            "workspace.create_draft",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=toolkit.registry,
        )
        task = _workspace_task(scope)
        compile_templates(bundle, task, contract_registry=toolkit.registry)
        executor = SkillExecutor(
            registry,
            runtime=_workspace_runtime(scope),
            driver=cast(Any, toolkit),
            contract_registry=toolkit.registry,
            controller=controller,
            clock=clock,
            authority=authority,
        )
        result = await executor.run(task, command=_command(task, scope, "workspace.create_draft"))
        assert result.status == RunStatus.VERIFIED, result.diagnostic
        assert result.dispatched == 1
        target = root / "drafts" / "note.txt"
        assert target.read_text(encoding="utf-8") == "synthetic body\n"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    finally:
        await toolkit.close()
        registry.close()
