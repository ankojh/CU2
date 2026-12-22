"""Ticket 10 concrete-lane integration tests: real Toolkit and Chromium fixture.

The Toolkit test runs in the default offline suite. The orders Chromium test is
marked ``browser``/``allow_loopback`` and uses the ticket 06 loopback orders
fixture with a fresh isolated context; no live network/provider calls.
"""

from __future__ import annotations

import datetime
import os
import stat
from pathlib import Path
from typing import Any, cast

import pytest
from bench.cases import find_case
from bench.fixtures import start

from deskagent.contracts import (
    Check,
    CheckOp,
    FakeClock,
    ResultStatus,
    Scope,
    Slot,
    SlotKind,
    Step,
    StepArg,
    StepOp,
    Task,
    VerdictState,
    new_uuid4,
)
from deskagent.drivers.browser import BrowserDriver
from deskagent.drivers.tools import (
    Toolkit,
    WorkspaceDescriptor,
    load_tools_profile,
)
from deskagent.knowledge import (
    ExplicitSkillCommand,
    Grant,
    KnowledgeRegistry,
    RunStatus,
    SkillExecutor,
    SkillRuntimeContext,
    local_operator,
)
from deskagent.safety import (
    PermitAuthority,
    StopController,
    authorize,
    classify,
)
from deskagent.state import FakeKeychain, Journal

NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)


def _slot(value: str | int | bool, *, kind: str = "text", origin: str = "user") -> Slot:
    return Slot(kind=SlotKind(kind), value=value, origin=origin)  # type: ignore[arg-type]


def _workspace(base: Path) -> tuple[Path, WorkspaceDescriptor, Journal]:
    root = base / "workspace"
    (root / "drafts").mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    os.chmod(root / "drafts", 0o700)
    descriptor = WorkspaceDescriptor(id="ws1", root=root, draft_dir="drafts")
    journal = Journal(
        data_dir=base / "journal",
        keychain=FakeKeychain(),
        allowed_roots=[root],
        mono_ns=lambda: 5_000_000_000,
    )
    return root, descriptor, journal


def _search_task(scope: Scope, query: str) -> Task:
    return Task(
        v=1,
        id=new_uuid4(),
        profile="orders.search",
        goal="Search the orders fixture with reviewed read-back",
        scope_id=scope.id,
        slots={"query": _slot(query, origin="user")},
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


def _search_runtime(scope: Scope) -> SkillRuntimeContext:
    return SkillRuntimeContext(
        scope=scope,
        profile_version="orders.search@1",
        locale="en-US",
        origin=scope.origins[0],
        grant=Grant(profile="orders.search"),
        now_utc=lambda: NOW,
    )


async def _run_builtin_search(
    tmp_path: Path,
    fixture: Any,
    driver: BrowserDriver,
) -> tuple[RunStatus, Any]:
    handle = fixture.public_handle()
    scope = handle.scope
    registry = KnowledgeRegistry(tmp_path / "data", clock=lambda: NOW)
    registry.install_builtin(
        "orders.search",
        scope=scope,
        operator=local_operator(),
        activate=True,
        contract_registry=driver.registry,
    )
    task = _search_task(scope, scope_query_for(fixture))
    try:
        executor = SkillExecutor(
            registry,
            runtime=_search_runtime(scope),
            driver=cast(Any, driver),
            contract_registry=driver.registry,
        )
        result = await executor.run(
            task,
            command=ExplicitSkillCommand(
                task_id=task.id, scope_id=scope.id, skill_name="orders.search"
            ),
        )
        return result.status, result
    finally:
        registry.close()


def scope_query_for(fixture: Any) -> str:
    return str(fixture.task.slots["query"].value)


def _search_check() -> Check:
    return Check(
        reader="orders_search_reader",
        subject="orders:search",
        field="query",
        op=CheckOp.EQ,
        expected_slot="query",
    )


async def _direct_fill(driver: BrowserDriver, scope: Scope, task: Task) -> None:
    deadline = driver.controller.now_ns() + 5_000_000_000
    observation = await driver.observe(scope, deadline)
    ref = next(
        node.ref
        for node in observation.nodes
        if node.role == "textbox" and node.label == "Search orders"
    )
    step = Step(
        op=StepOp.FILL,
        target=ref,
        args=[StepArg(name="value", slot="query")],
        x=None,
        y=None,
    )
    intent = driver.resolve(step, observation, task)
    surface = driver.policy_surface(observation, scope, intent, task)
    decision = classify(intent, task, surface)
    assert decision.allowed, (decision.reason, decision.reasons)
    permit = authorize(intent, None, decision=decision, authority=driver.authority)
    result = await driver.dispatch(intent, permit)
    assert result.status == ResultStatus.OK, result


@pytest.mark.asyncio
async def test_workspace_builtin_with_real_toolkit_owned_journal(tmp_path: Path) -> None:
    root, descriptor, journal = _workspace(tmp_path)
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account="tenant-tools-test",
        roots=[str(root)],
        origins=[],
        windows=[],
        policy_rev=1,
    )
    profile = load_tools_profile().isolated_demo(workspaces=[descriptor])
    clock = FakeClock(5_000_000_000)
    controller = StopController(clock=clock)
    authority = PermitAuthority(controller, clock=clock)
    toolkit = Toolkit(
        profile,
        controller=controller,
        authority=authority,
        clock=clock,
        journal=journal,
    )
    registry = KnowledgeRegistry(tmp_path / "data", clock=lambda: NOW)
    try:
        registry.install_builtin(
            "workspace.create_draft",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=toolkit.registry,
        )
        task = Task(
            v=1,
            id=new_uuid4(),
            profile="workspace.draft",
            goal="concrete Toolkit boundary",
            scope_id=scope.id,
            slots={
                "dest": _slot("drafts/toolkit.txt"),
                "body": _slot("toolkit body\n", origin="trusted_read"),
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
            allow=["workspace.create_draft", "workspace.read_text"],
            deadline_ms=15_000,
        )
        runtime = SkillRuntimeContext(
            scope=scope,
            profile_version="workspace.draft@1",
            locale="en-US",
            bundle_id="deskagent.workspace.fixture",
            grant=Grant(profile="workspace.draft"),
            now_utc=lambda: NOW,
        )
        other_journal = Journal(
            data_dir=tmp_path / "journal2",
            keychain=FakeKeychain(),
            allowed_roots=[root],
            mono_ns=clock.now_ns,
        )
        try:
            with pytest.raises(Exception) as conflict:
                SkillExecutor(
                    registry,
                    runtime=runtime,
                    driver=cast(Any, toolkit),
                    contract_registry=toolkit.registry,
                    controller=controller,
                    clock=clock,
                    authority=authority,
                    journal=other_journal,
                )
            assert "one receipt writer" in str(conflict.value)
        finally:
            other_journal.close()
        # Passing the same driver journal is allowed and still has one writer.
        executor = SkillExecutor(
            registry,
            runtime=runtime,
            driver=cast(Any, toolkit),
            contract_registry=toolkit.registry,
            controller=controller,
            clock=clock,
            authority=authority,
            journal=journal,
        )
        result = await executor.run(
            task,
            command=ExplicitSkillCommand(
                task_id=task.id, scope_id=scope.id, skill_name="workspace.create_draft"
            ),
        )
        assert result.status == RunStatus.VERIFIED, result.diagnostic
        assert result.dispatched == 1
        assert [receipt.state for receipt in result.receipts] == ["VERIFIED"]
        target = root / "drafts" / "toolkit.txt"
        assert target.read_text(encoding="utf-8") == "toolkit body\n"
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        # Toolkit owned the only durable receipt writer: exactly one verified row.
        durable = journal.list_receipts()
        assert len(durable) == 1
        assert durable[0].id == result.receipts[0].action_id
        assert durable[0].state.value == "VERIFIED"
    finally:
        await toolkit.close()
        journal.close()
        registry.close()


@pytest.mark.browser
@pytest.mark.allow_loopback
@pytest.mark.asyncio
async def test_orders_builtin_with_real_orders_chromium_fixture(tmp_path: Path) -> None:
    case = find_case("d01")
    fixture = start(case)
    registry: KnowledgeRegistry | None = None
    driver: BrowserDriver | None = None
    try:
        handle = fixture.public_handle()
        scope = handle.scope
        before_state = fixture.build_state()
        assert before_state["orders"]["selection"] is None
        driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
        task = _search_task(scope, case.slot_text("query"))
        registry = KnowledgeRegistry(tmp_path / "data", clock=lambda: NOW)
        registry.install_builtin(
            "orders.search",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=driver.registry,
        )
        executor = SkillExecutor(
            registry,
            runtime=_search_runtime(scope),
            driver=cast(Any, driver),
            contract_registry=driver.registry,
        )
        result = await executor.run(
            task,
            command=ExplicitSkillCommand(
                task_id=task.id, scope_id=scope.id, skill_name="orders.search"
            ),
        )
        assert result.status == RunStatus.VERIFIED, result.diagnostic
        assert result.dispatched == 2
        after_state = fixture.build_state()
        # The search stack never selects or overwrites persisted selection.
        assert after_state["orders"]["selection"] is None
        events = fixture.events()
        assert sum(1 for event in events if event["kind"] == "search") == 1
        assert not any(event["kind"] in ("select", "selection_checked") for event in events)
    finally:
        if driver is not None:
            await driver.close()
        if registry is not None:
            registry.close()
        fixture.teardown()


@pytest.mark.browser
@pytest.mark.allow_loopback
@pytest.mark.asyncio
async def test_orders_search_false_positive_status_dom_only_is_rejected(
    tmp_path: Path,
) -> None:
    case = find_case("d01")
    fixture = start(case)
    driver: BrowserDriver | None = None
    try:
        scope = fixture.public_handle().scope
        driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
        await driver.start(scope)
        await driver.session.page.evaluate(
            """() => {
              document.getElementById('search').onclick = () => {
                document.getElementById('status').textContent = 'Loaded 1 row';
              };
            }"""
        )
        status, result = await _run_builtin_search(tmp_path, fixture, driver)
        assert status == RunStatus.QUARANTINED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == "unexpected_postcondition"
        assert await driver.session.page.locator("#results li").count() == 0
        events = fixture.events()
        assert not any(event["kind"] == "search" for event in events)
        assert fixture.build_state()["orders"]["selection"] is None
    finally:
        if driver is not None:
            await driver.close()
        fixture.teardown()


@pytest.mark.browser
@pytest.mark.allow_loopback
@pytest.mark.asyncio
async def test_orders_search_wrong_rendered_result_ids_rejected(tmp_path: Path) -> None:
    case = find_case("d01")
    fixture = start(case)
    driver: BrowserDriver | None = None
    try:
        scope = fixture.public_handle().scope
        driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
        await driver.start(scope)
        await driver.session.page.evaluate(
            """() => {
              document.getElementById('search').onclick = async () => {
                const response = await fetch('/api/search', {
                  method: 'POST',
                  headers: {'Content-Type': 'application/json'},
                  body: JSON.stringify({
                    query: document.getElementById('query').value, page: 0
                  })
                });
                await response.json();
                const ul = document.getElementById('results');
                ul.replaceChildren();
                const li = document.createElement('li');
                const button = document.createElement('button');
                button.textContent = 'Fake row (#999)';
                button.dataset.orderId = '999';
                li.appendChild(button);
                ul.appendChild(li);
                document.getElementById('status').textContent = 'Loaded 1 row';
              };
            }"""
        )
        status, result = await _run_builtin_search(tmp_path, fixture, driver)
        assert status == RunStatus.QUARANTINED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == "unexpected_postcondition"
        assert await driver.session.page.locator("#results li").count() == 1
        events = fixture.events()
        assert sum(1 for event in events if event["kind"] == "search") == 1
        assert fixture.build_state()["orders"]["selection"] is None
    finally:
        if driver is not None:
            await driver.close()
        fixture.teardown()


@pytest.mark.browser
@pytest.mark.allow_loopback
@pytest.mark.asyncio
async def test_orders_search_pending_status_poll_chain_verified(
    tmp_path: Path,
) -> None:
    case = find_case("d01").model_copy(update={"fault": "delayed_rows"})
    fixture = start(case)
    registry: KnowledgeRegistry | None = None
    driver: BrowserDriver | None = None
    try:
        handle = fixture.public_handle()
        scope = handle.scope
        driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
        task = _search_task(scope, case.slot_text("query"))
        registry = KnowledgeRegistry(tmp_path / "data", clock=lambda: NOW)
        registry.install_builtin(
            "orders.search",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=driver.registry,
        )
        executor = SkillExecutor(
            registry,
            runtime=_search_runtime(scope),
            driver=cast(Any, driver),
            contract_registry=driver.registry,
        )
        result = await executor.run(
            task,
            command=ExplicitSkillCommand(
                task_id=task.id, scope_id=scope.id, skill_name="orders.search"
            ),
        )
        assert result.status == RunStatus.VERIFIED, result.diagnostic
        events = fixture.events()
        assert sum(1 for event in events if event["kind"] == "search") == 1
        assert sum(1 for event in events if event["kind"] == "search_pending") == 1
        assert fixture.build_state()["orders"]["selection"] is None
    finally:
        if driver is not None:
            await driver.close()
        if registry is not None:
            registry.close()
        fixture.teardown()


@pytest.mark.browser
@pytest.mark.allow_loopback
@pytest.mark.asyncio
async def test_orders_search_stale_evidence_invalidated_by_new_action(
    tmp_path: Path,
) -> None:
    case = find_case("d01")
    fixture = start(case)
    driver: BrowserDriver | None = None
    try:
        scope = fixture.public_handle().scope
        driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
        status, result = await _run_builtin_search(tmp_path, fixture, driver)
        assert status == RunStatus.VERIFIED, result.diagnostic
        events_before = fixture.events()
        assert sum(1 for event in events_before if event["kind"] == "search") == 1
        task = _search_task(scope, case.slot_text("query"))
        deadline = driver.controller.now_ns() + 5_000_000_000
        first = await driver.read(_search_check(), deadline)
        assert first.state == VerdictState.PASS
        # New local action invalidates old search evidence even though the old
        # DOM rows/status are still rendered and unchanged.
        await _direct_fill(driver, scope, task)
        assert await driver.session.page.locator("#results li").count() > 0
        stale_deadline = driver.controller.now_ns() + 5_000_000_000
        stale = await driver.read(_search_check(), stale_deadline)
        assert stale.state == VerdictState.FAIL
        events_after = fixture.events()
        assert sum(1 for event in events_after if event["kind"] == "search") == 1
        assert fixture.build_state()["orders"]["selection"] is None
    finally:
        if driver is not None:
            await driver.close()
        fixture.teardown()
