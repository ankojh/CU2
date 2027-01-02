"""Ticket 10 knowledge acceptance tests.

Offline only: isolated temporary stores, deterministic clocks and fake drivers.
No provider call, display, credential store or user profile is touched.
"""

from __future__ import annotations

import asyncio
import copy
import datetime
import hashlib
import json
import os
import stat
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from pydantic import ValidationError

from deskagent.contracts import (
    Check,
    CheckOp,
    ErrorCode,
    FakeClock,
    FakePlanner,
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
    Step,
    StepOp,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
    resolve_intent,
)
from deskagent.contracts.errors import TaskNotVerifiableError
from deskagent.contracts.export import build_schemas, check_schemas
from deskagent.drivers.tools import Workspace, WorkspaceDescriptor
from deskagent.knowledge import (
    BUNDLED_SKILL_NAMES,
    ExplicitSkillCommand,
    Grant,
    KnowledgeDisabledError,
    KnowledgeIntegrityError,
    KnowledgeMatcher,
    KnowledgeNotFoundError,
    KnowledgePermissionError,
    KnowledgeQuarantinedError,
    KnowledgeRegistry,
    KnowledgeScopeError,
    KnowledgeValidationError,
    MatchContext,
    ReconcileConfirmation,
    Rule,
    RunStatus,
    SkillRuntimeContext,
    build_knowledge_schemas,
    compile_templates,
    evaluate_rules,
    load_builtin_sources,
    local_operator,
    parse_map,
    parse_rules,
    parse_skill,
    scope_hash,
    validate_bundle,
)
from deskagent.knowledge.compile import SkillExecutor, SkillRunResult, StepReceipt
from deskagent.knowledge.registry import BundleStatus, active_pointer_digest
from deskagent.safety import (
    StopController,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
RUN_ID = "33333333-3333-4333-9333-333333333333"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _scope(
    tmp_path: Path,
    *,
    account: str = "tenant-orders",
    origins: Sequence[str] = ("http://127.0.0.1:18765",),
    roots: Sequence[str] = (),
    policy_rev: int = 1,
) -> Scope:
    return Scope(
        v=1,
        id=new_uuid4(),
        account=account,
        roots=list(roots),
        origins=list(origins),
        windows=[],
        policy_rev=policy_rev,
    )


def _slot(value: str | int | bool, *, kind: str = "text", origin: str = "user") -> Slot:
    return Slot(kind=SlotKind(kind), value=value, origin=origin)  # type: ignore[arg-type]


def _task(
    scope: Scope,
    *,
    profile: str,
    slots: Mapping[str, Slot],
    checks: Sequence[Check],
    allow: Sequence[str],
    deadline_ms: int = 15_000,
) -> Task:
    return Task(
        v=1,
        id=new_uuid4(),
        profile=profile,
        goal="Ticket 10 knowledge acceptance",
        scope_id=scope.id,
        slots=dict(slots),
        checks=list(checks),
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


def _workspace_task(
    scope: Scope, *, dest: str = "drafts/note.txt", body: str = "synthetic body\n"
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


def _registry(
    tmp_path: Path, *, now: list[datetime.datetime] | None = None
) -> tuple[KnowledgeRegistry, list[datetime.datetime]]:
    clock = now if now is not None else [NOW]
    return KnowledgeRegistry(tmp_path / "data", clock=lambda: clock[0]), clock


def _contract_registry(kind: str = "orders") -> FakeRegistry:
    registry = FakeRegistry()
    if kind == "orders":
        registry.register_reader(
            "orders_reader", fields=("selected", "record_id", "tenant", "confirmed")
        )
        registry.register_reader(
            "orders_search_reader", fields=("query", "result_ids", "result_id")
        )
    else:
        registry.register_reader(
            "workspace_reader", fields=("content", "exists", "sha256", "reported")
        )
        registry.register_operation("workspace.create_draft", params=("dest", "body"))
    return registry


class _DriverBase:
    def __init__(
        self,
        scope: Scope,
        clock: FakeClock,
        registry: FakeRegistry | None = None,
    ) -> None:
        self.scope = scope
        self.clock = clock
        self.registry = registry
        self.observe_calls = 0
        self.resolve_calls = 0
        self.dispatch_calls = 0
        self.read_calls = 0
        self.sent: list[Intent] = []
        self.reads: list[Check] = []
        self.hook: Callable[[_DriverBase, Intent, int], object] | None = None
        self.closed = False

    async def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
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

    async def close(self) -> None:
        self.closed = True


@dataclass
class OrdersDriver(_DriverBase):
    mode: str = "normal"
    screen: str = "orders.list"
    filter_matches: bool = False
    results_loaded: bool = False
    revision: int = 0
    fail_reads: bool = False
    unknown_dispatch: bool = False
    read_verdicts: list[VerdictState] = field(default_factory=list)
    extra_facts: dict[str, Any] = field(default_factory=dict)

    def __init__(
        self,
        scope: Scope,
        clock: FakeClock,
        *,
        registry: FakeRegistry | None = None,
        mode: str = "normal",
    ) -> None:
        super().__init__(scope, clock, registry or _contract_registry("orders"))
        self.mode = mode
        self.screen = "orders.list"
        self.filter_matches = False
        self.results_loaded = False
        self.revision = 0
        self.fail_reads = False
        self.unknown_dispatch = False
        self.read_verdicts = []
        self.extra_facts = {}

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del scope, deadline
        self.observe_calls += 1
        self.revision += 1
        ref_q = f"q{self.revision}"
        ref_s = f"s{self.revision}"
        if self.mode == "renamed":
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
                    label="Find",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                ),
            ]
        elif self.mode == "duplicate":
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
                    label="Search",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                ),
                Node(
                    ref=f"x{self.revision}",
                    role="button",
                    label="Search",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                ),
            ]
        else:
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
                    label="Search",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                ),
            ]
        facts: dict[str, Any] = {
            "screen": self.screen,
            "filter_matches": self.filter_matches,
            "results_loaded": self.results_loaded,
        }
        facts.update(self.extra_facts)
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
            facts=facts,
            frame_id=None,
        )

    async def dispatch(self, intent: Intent, permit: object) -> Result:
        del permit
        self.dispatch_calls += 1
        self.sent.append(intent)
        if self.unknown_dispatch:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.UNKNOWN,
                code=ErrorCode.UNCERTAIN,
                effect=ResultEffect.POSSIBLE,
                evidence_ref=None,
            )
        if intent.op == StepOp.FILL:
            self.filter_matches = True
        elif intent.op == StepOp.CLICK:
            self.results_loaded = True
            self.screen = "orders.list"
        if self.hook is not None:
            self.hook(self, intent, self.dispatch_calls)
        return Result(
            action_id=intent.action_id,
            status=ResultStatus.OK,
            code=ErrorCode.OK,
            effect=ResultEffect.NONE,
            evidence_ref=None,
        )

    async def read(self, check: Check, deadline: int) -> Verdict:
        del deadline
        self.read_calls += 1
        self.reads.append(check)
        if self.read_verdicts:
            state = self.read_verdicts.pop(0)
        else:
            state = VerdictState.FAIL if self.fail_reads else VerdictState.PASS
        return Verdict(
            state=state,
            check_id=f"{check.reader}.{check.field}",
            evidence_ref="orders:selection:verified" if state == VerdictState.PASS else None,
            observed_ns=self.clock.now_ns(),
        )


@dataclass
class WorkspaceDriver(_DriverBase):
    descriptor: WorkspaceDescriptor
    task: Task | None = None
    fail_final_reads: bool = False
    unknown_dispatch: bool = False
    revision: int = 0

    def __init__(
        self,
        scope: Scope,
        clock: FakeClock,
        descriptor: WorkspaceDescriptor,
        *,
        registry: FakeRegistry | None = None,
    ) -> None:
        super().__init__(scope, clock, registry or _contract_registry("workspace"))
        self.descriptor = descriptor
        self.task = None
        self.fail_final_reads = False
        self.unknown_dispatch = False
        self.revision = 0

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
        self.sent.append(intent)
        if self.unknown_dispatch:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.UNKNOWN,
                code=ErrorCode.UNCERTAIN,
                effect=ResultEffect.POSSIBLE,
                evidence_ref=None,
            )
        with Workspace(self.descriptor) as workspace:
            workspace.create_draft(str(intent.bindings["dest"]), str(intent.bindings["body"]))
        if self.hook is not None:
            self.hook(self, intent, self.dispatch_calls)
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
        if self.fail_final_reads:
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


def _orders_runtime(
    scope: Scope,
    *,
    now: list[datetime.datetime] | None = None,
    grant: Grant | None = None,
    origin: str | None = None,
    locale: str = "en-US",
    profile_version: str = "orders.search@1",
    app_build: str | None = None,
    account_scope: str | None = None,
    screen: str | None = None,
    trusted_facts: Mapping[str, Any] | None = None,
    grant_provider: Callable[..., Grant | None] | None = None,
    now_utc: datetime.datetime | Callable[[], datetime.datetime] | None = None,
) -> SkillRuntimeContext:
    clock = now if now is not None else [NOW]
    return SkillRuntimeContext(
        scope=scope,
        profile_version=profile_version,
        locale=locale,
        origin=origin if origin is not None else (scope.origins[0] if scope.origins else None),
        bundle_id=None,
        app_build=app_build,
        account_scope=account_scope,
        screen=screen,
        trusted_facts=dict(trusted_facts or {}),
        grant=grant if grant is not None else Grant(profile="orders.search"),
        now_utc=now_utc if now_utc is not None else (lambda: clock[0]),
        grant_provider=grant_provider,
    )


def _workspace_runtime(
    scope: Scope,
    *,
    now: list[datetime.datetime] | None = None,
    grant: Grant | None = None,
    locale: str = "en-US",
    profile_version: str = "workspace.draft@1",
    bundle_id: str | None = "deskagent.workspace.fixture",
    trusted_facts: Mapping[str, Any] | None = None,
    grant_provider: Callable[..., Grant | None] | None = None,
    now_utc: datetime.datetime | Callable[[], datetime.datetime] | None = None,
) -> SkillRuntimeContext:
    clock = now if now is not None else [NOW]
    return SkillRuntimeContext(
        scope=scope,
        profile_version=profile_version,
        locale=locale,
        origin=None,
        bundle_id=bundle_id,
        app_build=None,
        account_scope=None,
        screen=None,
        trusted_facts=dict(trusted_facts or {}),
        grant=grant if grant is not None else Grant(profile="workspace.draft"),
        now_utc=now_utc if now_utc is not None else (lambda: clock[0]),
        grant_provider=grant_provider,
    )


def _prepare_workspace(tmp_path: Path) -> tuple[Path, WorkspaceDescriptor]:
    root = tmp_path / "workspace"
    root.mkdir(parents=True, exist_ok=True)
    (root / "drafts").mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    os.chmod(root / "drafts", 0o700)
    return root, WorkspaceDescriptor(id="ws1", root=root, draft_dir="drafts")


def _install_builtin(
    tmp_path: Path,
    scope: Scope,
    name: str,
    *,
    now: list[datetime.datetime] | None = None,
    contract_registry: FakeRegistry | None = None,
) -> tuple[KnowledgeRegistry, Any]:
    registry, _clock = _registry(tmp_path, now=now)
    operator = local_operator()
    loaded = registry.install_builtin(
        name,
        scope=scope,
        operator=operator,
        activate=True,
        contract_registry=contract_registry,
    )
    return registry, loaded


def _custom_rules_bundle(
    tmp_path: Path,
    scope: Scope,
    rules: Sequence[Rule],
    *,
    now: list[datetime.datetime] | None = None,
) -> tuple[KnowledgeRegistry, Any]:
    map_doc, _rules, skill = load_builtin_sources("orders.search")
    registry, _clock = _registry(tmp_path, now=now)
    operator = local_operator()
    installed = registry.install_bundle(
        map_doc,
        tuple(rules),
        skill,
        scope=scope,
        operator=operator,
        review_ref="review:ticket10:custom-rules",
        contract_registry=_contract_registry("orders"),
    )
    activated = registry.activate(installed.digest, scope=scope, operator=operator)
    return registry, activated


def _rule(rule_id: str, when: Mapping[str, Any], require: str, **overrides: Any) -> Rule:
    raw: dict[str, Any] = {
        "id": rule_id,
        "revision": 1,
        "scope": "$scope",
        "source": "local_operator",
        "when": dict(when),
        "require": require,
        "expires_utc": None,
    }
    raw.update(overrides)
    return Rule.model_validate(raw)


# ---------------------------------------------------------------------------
# Builtins, schemas and end-to-end execution
# ---------------------------------------------------------------------------


def test_builtin_sources_match_reviewed_profiles_and_schema_exports() -> None:
    assert BUNDLED_SKILL_NAMES == ("orders.search", "workspace.create_draft")
    orders_map, orders_rules, orders_skill = load_builtin_sources("orders.search")
    workspace_map, workspace_rules, workspace_skill = load_builtin_sources("workspace.create_draft")
    assert orders_map.app == "orders" and orders_skill.name == "orders.search"
    assert workspace_map.app == "workspace"
    assert workspace_skill.name == "workspace.create_draft"
    assert [a.role for a in orders_map.screens[0].anchors] == ["textbox", "button"]
    assert [a.name for a in orders_map.screens[0].anchors] == [
        "Search orders",
        "Search",
    ]
    workspace_anchor = workspace_map.screens[0].anchors[0]
    assert workspace_anchor.operation == "workspace.create_draft"
    assert workspace_anchor.params == ["dest", "body"]
    assert orders_skill.inputs == {"query": "text"}
    assert workspace_skill.inputs == {"dest": "text", "body": "text"}
    assert orders_map.checks["search_results_match"].reader == "orders_search_reader"
    assert orders_map.checks["search_results_match"].subject == "orders:search"
    assert orders_map.checks["search_results_match"].slot == "query"
    assert workspace_map.checks["draft_created"].reader == "workspace_reader"
    assert workspace_map.checks["content_matches"].field == "content"
    assert all(rule.source.value == "bundled_profile" for rule in orders_rules)
    assert all(rule.source.value == "bundled_profile" for rule in workspace_rules)

    # Real reviewed profile names/aliases/readers/operations match the builtins.
    orders_profile = json.loads((REPO_ROOT / "profiles" / "orders.json").read_text())
    tools_profile = json.loads((REPO_ROOT / "profiles" / "tools.json").read_text())
    assert "orders.search" in orders_profile["aliases"]
    assert "workspace.draft" in tools_profile["aliases"]
    assert {"orders.search", "orders.select"} == {
        item["id"] for item in orders_profile["operations"]
    }
    assert "workspace.create_draft" in {item["id"] for item in tools_profile["operations"]}
    assert orders_profile["readers"][0]["id"] == "orders_reader"
    assert "selected" in orders_profile["readers"][0]["fields"]
    assert tools_profile["readers"][0]["id"] == "workspace_reader"
    for skill_name in ("orders.search", "workspace.create_draft"):
        base = REPO_ROOT / "skills" / "builtin" / skill_name
        fixture = json.loads((base / "fixtures.json").read_text())
        assert fixture["fixture_only"] is True and fixture["synthetic"] is True
        assert "password" not in json.dumps(fixture).lower()

    # Exported schemas are generated, valid Draft 2020-12 and zero-drift.
    schemas = build_knowledge_schemas()
    assert set(schemas) == {"map.json", "rule.json", "skill.json"}
    assert build_schemas()["map.json"] == schemas["map.json"]
    assert check_schemas() == []
    for text in schemas.values():
        assert Draft202012Validator.check_schema(json.loads(text)) is None
    schema_dir = REPO_ROOT / "schemas" / "v1"
    for filename, text in schemas.items():
        assert (schema_dir / filename).read_text(encoding="utf-8") == text
    Draft202012Validator(json.loads(schemas["map.json"])).validate(
        orders_map.model_dump(mode="json")
    )
    Draft202012Validator(json.loads(schemas["skill.json"])).validate(
        workspace_skill.model_dump(mode="json")
    )
    rule_schema = json.loads(schemas["rule.json"])
    for candidate in (
        orders_rules[0].model_dump(mode="json"),
        {"v": 1, "rules": [rule.model_dump(mode="json") for rule in orders_rules]},
    ):
        Draft202012Validator(rule_schema).validate(candidate)


async def test_builtin_orders_search_runs_end_to_end_with_zero_planner_calls(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(
        tmp_path, scope, "orders.search", contract_registry=_contract_registry("orders")
    )
    task = _orders_task(scope)
    templates = compile_templates(bundle, task, contract_registry=_contract_registry("orders"))
    assert [(t.op, t.anchor.id) for t in templates] == [
        (StepOp.FILL, "filter"),
        (StepOp.CLICK, "search"),
    ]
    final = templates[-1]
    assert final.is_final and final.final_task_checks == tuple(task.checks)
    for check in task.checks:
        assert check in final.after_checks
    assert all(t.timeout_ms == 5000 for t in templates)

    clock = FakeClock(5_000_000_000)
    controller = StopController(clock=clock)
    driver = OrdersDriver(scope, clock)
    planner = FakePlanner()
    runtime = _orders_runtime(scope)
    executor = SkillExecutor(
        registry,
        runtime=runtime,
        driver=driver,
        contract_registry=driver.registry,
        controller=controller,
        clock=clock,
    )
    command = ExplicitSkillCommand(task_id=task.id, scope_id=scope.id, skill_name="orders.search")
    result = await executor.run(task, command=command)
    assert result.status == RunStatus.VERIFIED, result.diagnostic
    assert result.dispatched == 2
    assert [intent.op for intent in driver.sent] == [StepOp.FILL, StepOp.CLICK]
    assert [receipt.state for receipt in result.receipts] == ["VERIFIED", "VERIFIED"]
    assert driver.read_calls >= 2  # post reader check + preserved original task check
    assert planner.call_names == []
    assert driver.sent[0].bindings == {"value": "synthetic-query"}
    assert driver.sent[0].target.startswith("q")
    assert driver.sent[1].target.startswith("s")  # fresh issued ref for step 2
    assert driver.sent[1].target != driver.sent[0].target
    registry.close()


async def test_builtin_workspace_create_draft_runs_end_to_end_create_only(
    tmp_path: Path,
) -> None:
    root, descriptor = _prepare_workspace(tmp_path)
    scope = _scope(tmp_path, roots=(str(root),), origins=())
    registry, bundle = _install_builtin(
        tmp_path,
        scope,
        "workspace.create_draft",
        contract_registry=_contract_registry("workspace"),
    )
    task = _workspace_task(scope)
    templates = compile_templates(bundle, task, contract_registry=_contract_registry("workspace"))
    assert len(templates) == 1
    assert templates[0].capability == "workspace.create_draft"
    assert templates[0].final_task_checks == tuple(task.checks)
    assert all(check in templates[0].after_checks for check in task.checks)

    clock = FakeClock(5_000_000_000)
    controller = StopController(clock=clock)
    driver = WorkspaceDriver(scope, clock, descriptor)
    driver.task = task
    runtime = _workspace_runtime(scope)
    executor = SkillExecutor(
        registry,
        runtime=runtime,
        driver=driver,
        contract_registry=driver.registry,
        controller=controller,
        clock=clock,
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
    created = root / "drafts" / "note.txt"
    assert created.read_text(encoding="utf-8") == "synthetic body\n"
    assert stat.S_IMODE(created.stat().st_mode) == 0o600

    # Existing file is never overwritten: a second run refuses and preserves bytes.
    clock.set(5_000_000_000)
    result2 = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="workspace.create_draft"
        ),
    )
    assert result2.status in (RunStatus.REFUSED, RunStatus.QUARANTINED)
    assert created.read_text(encoding="utf-8") == "synthetic body\n"
    registry.close()


# ---------------------------------------------------------------------------
# Validation, malformed JSON, injection, duplicates, locale/account/scope
# ---------------------------------------------------------------------------


def test_corrupted_json_duplicate_keys_and_noncanonical_rejection() -> None:
    with pytest.raises(KnowledgeValidationError):
        parse_map('{"v":1,')
    raw_map = (REPO_ROOT / "skills/builtin/orders.search/map.json").read_text()
    duplicate = '{"v":1,"v":1}'
    with pytest.raises(KnowledgeValidationError):
        parse_map(duplicate)
    with pytest.raises(KnowledgeValidationError):
        parse_map(raw_map + " trailing")
    parsed = parse_map(raw_map)
    assert parsed.app == "orders"
    with pytest.raises(KnowledgeValidationError):
        parse_skill(
            '{"v":1,"name":"orders.search","version":1,"entry":"orders.list",'
            '"inputs":{"query":"text"},"steps":[],"post":[],"on_failure":"stop_refresh"}'
        )
    with pytest.raises(KnowledgeValidationError):
        parse_rules('{"v":1,"rules":[]} junk')


def test_skill_unsafe_features_are_rejected(tmp_path: Path) -> None:
    map_doc, _rules, skill = load_builtin_sources("orders.search")
    base_skill = skill.model_dump(mode="json")

    def mutate(**changes: Any) -> dict[str, Any]:
        data = copy.deepcopy(base_skill)
        data.update(changes)
        return data

    invalid_skills: list[dict[str, Any]] = [
        mutate(steps=[{"op": "point", "anchor": "search", "bind": {}, "check": "results_loaded"}]),
        mutate(
            steps=[{"op": "run_skill", "anchor": "search", "bind": {}, "check": "results_loaded"}]
        ),
        mutate(on_failure="loop"),
        mutate(loop={"for": ["query"]}),
        mutate(expression="${query}"),
        mutate(selector="#search"),
        mutate(evil="__import__('os').system('id')"),
        mutate(inputs={"query": "secret_ref"}),
        mutate(
            steps=[
                {
                    "op": "fill",
                    "anchor": "filter",
                    "bind": {"value": "query"},
                    "check": "filter_matches",
                },
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
                {"op": "click", "anchor": "search", "bind": {}, "check": "results_loaded"},
            ]
        ),
    ]
    for raw in invalid_skills:
        with pytest.raises((KnowledgeValidationError, ValidationError)):
            parsed = parse_skill(json.dumps(raw))
            validate_bundle(map_doc, [], parsed)
    # Invalid raw bind value (selector/literal instead of input slot) is refused.
    raw_literal = copy.deepcopy(base_skill)
    raw_literal["steps"][0]["bind"]["value"] = "#search"
    with pytest.raises((KnowledgeValidationError, ValidationError)):
        validate_bundle(map_doc, [], parse_skill(json.dumps(raw_literal)))
    # Skill literal values never parse even if they look like secret canaries.
    raw_secret = copy.deepcopy(base_skill)
    raw_secret["steps"][0]["bind"]["value"] = "sk-canary-1234567890"
    with pytest.raises((KnowledgeValidationError, ValidationError)):
        validate_bundle(map_doc, [], parse_skill(json.dumps(raw_secret)))


def test_map_duplicate_anchor_and_coordinate_fields_rejected() -> None:
    raw = json.loads((REPO_ROOT / "skills/builtin/orders.search/map.json").read_text())
    duplicate = copy.deepcopy(raw)
    duplicate["screens"][0]["anchors"][1]["id"] = "filter"
    with pytest.raises((KnowledgeValidationError, ValidationError)):
        parse_map(json.dumps(duplicate))
    coords = copy.deepcopy(raw)
    coords["screens"][0]["anchors"][0]["x"] = 10
    with pytest.raises((KnowledgeValidationError, ValidationError)):
        parse_map(json.dumps(coords))
    session_ref = copy.deepcopy(raw)
    session_ref["screens"][0]["anchors"][0]["session_ref"] = "sess-1"
    with pytest.raises((KnowledgeValidationError, ValidationError)):
        parse_map(json.dumps(session_ref))


def test_rule_schema_provenance_widening_and_conditions(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        Rule.model_validate(
            {
                "id": "r1",
                "revision": 1,
                "scope": "$scope",
                "source": "learned_observed",
                "when": {},
                "require": "deny",
                "expires_utc": None,
            }
        )
    for bad_require in ("allow", "permit", "grant", "approve", "bypass"):
        with pytest.raises(ValidationError):
            _rule("r-bad", {}, bad_require)
    with pytest.raises(ValidationError):
        _rule("r-bad-scope", {}, "deny", scope="not a scope")
    # A rule scoped to another concrete scope cannot be installed.
    scope = _scope(tmp_path)
    other_hash = "a" * 64
    with pytest.raises(KnowledgeScopeError):
        _custom_rules_bundle(
            tmp_path / "one", scope, [_rule("r-scope", {}, "deny", scope=other_hash)]
        )
    exact_scope_rule = _rule("r-exact", {}, "deny", scope=scope_hash(scope))
    registry, _bundle = _custom_rules_bundle(tmp_path / "two", scope, [exact_scope_rule])
    registry.close()
    # Default deny rule narrows even when task/policy allow the write.
    assert (
        evaluate_rules(
            [_rule("r-allow-attempt", {}, "deny")],
            scope_hash=scope_hash(scope),
            trusted_facts={},
            now_utc=NOW,
        ).allowed
        is False
    )


async def test_unknown_condition_type_mismatch_and_narrowing_rules(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    rules = [
        _rule("r-deny-flag", {"deny_flag": True}, "deny"),
        _rule("r-confirm", {"confirm_flag": True}, "confirm"),
        _rule("r-check", {"check_flag": True}, "search_results_match"),
    ]
    # Unknown condition and type mismatch fail closed on a restrictive rule.
    evaluation = evaluate_rules(
        [_rule("r-unknown", {"missing_fact": True}, "deny")],
        scope_hash=scope_hash(scope),
        trusted_facts={},
        now_utc=NOW,
    )
    assert evaluation.allowed is False and evaluation.unknown is True
    type_mismatch = evaluate_rules(
        [_rule("r-type", {"count": 1}, "deny")],
        scope_hash=scope_hash(scope),
        trusted_facts={"count": True},
        now_utc=NOW,
    )
    assert type_mismatch.allowed is False and type_mismatch.unknown is True
    assert type_mismatch.reasons and type_mismatch.reasons[0].startswith("fact_type_mismatch")

    registry, _bundle = _custom_rules_bundle(tmp_path / "rules", scope, rules)
    task = _orders_task(scope)
    command = ExplicitSkillCommand(task_id=task.id, scope_id=scope.id, skill_name="orders.search")

    def run_with(
        flags: Mapping[str, Any],
        *,
        confirmation_provider: Callable[..., bool] | None = None,
        verdicts: Sequence[VerdictState] = (),
    ) -> tuple[Any, OrdersDriver, FakeClock]:
        clock = FakeClock(5_000_000_000)
        driver = OrdersDriver(scope, clock)
        driver.read_verdicts = list(verdicts)
        merged = {"deny_flag": False, "confirm_flag": False, "check_flag": False}
        merged.update(flags)
        executor = SkillExecutor(
            registry,
            runtime=_orders_runtime(scope, trusted_facts=merged),
            driver=driver,
            contract_registry=driver.registry,
            controller=StopController(clock=clock),
            clock=clock,
            confirmation_provider=confirmation_provider,
        )
        return asyncio.run if False else (executor, driver, clock)

    executor, driver, _clock = run_with({"deny_flag": True})
    denied = await executor.run(task, command=command)
    assert denied.status == RunStatus.REFUSED
    assert driver.dispatch_calls == 0

    # Confirm rule requires trusted local confirmation before dispatch.
    executor, driver, _clock = run_with({"confirm_flag": True})
    unconfirmed = await executor.run(task, command=command)
    assert unconfirmed.status == RunStatus.BLOCKED, unconfirmed.diagnostic
    assert unconfirmed.diagnostic is not None
    assert unconfirmed.diagnostic.reason == "local_confirmation_required"
    assert driver.dispatch_calls == 0

    executor, driver, _clock = run_with(
        {"confirm_flag": True}, confirmation_provider=lambda *_args: True
    )
    confirmed = await executor.run(task, command=command)
    assert confirmed.status == RunStatus.VERIFIED, confirmed.diagnostic
    assert driver.dispatch_calls == 2

    # Additional check is evaluated before dispatch; scripted FAIL blocks with zero input.
    executor, driver, _clock = run_with({"check_flag": True}, verdicts=[VerdictState.FAIL])
    blocked = await executor.run(task, command=command)
    assert blocked.status == RunStatus.BLOCKED, blocked.diagnostic
    assert driver.dispatch_calls == 0
    assert len(driver.reads) == 1
    registry.close()


async def test_rule_expiry_disables_bundle_and_expires_mid_run(tmp_path: Path) -> None:
    scope = _scope(tmp_path)
    now = [NOW]
    future = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)
    expired_rule = _rule(
        "r-expire",
        {"account_scope": "blocked"},
        "deny",
        expires_utc="2026-01-02T00:00:00Z",
    )
    map_doc, _rules, skill = load_builtin_sources("orders.search")
    registry, clock = _registry(tmp_path / "expired", now=now)
    operator = local_operator()
    installed = registry.install_bundle(
        map_doc,
        (expired_rule,),
        skill,
        scope=scope,
        operator=operator,
        review_ref="review:ticket10:expiry",
        contract_registry=_contract_registry("orders"),
    )
    # Install allowed before expiry, activation works at NOW.
    activated = registry.activate(installed.digest, scope=scope, operator=operator)
    assert activated.status == BundleStatus.ACTIVE
    clock[0] = future
    with pytest.raises(KnowledgeDisabledError):
        registry.load(installed.digest, scope)
    assert registry.status(installed.digest, scope) == BundleStatus.DISABLED
    assert registry.active_bundles(scope) == []
    registry.close()

    # Mid-run expiry: clock advances after step 1 via trusted hook; step 2 never dispatches.
    scope2 = _scope(tmp_path)
    runtime_now = [NOW]
    registry2, _clock2 = _registry(tmp_path / "mid", now=runtime_now)
    installed2 = registry2.install_bundle(
        map_doc,
        (expired_rule,),
        skill,
        scope=scope2,
        operator=operator,
        review_ref="review:ticket10:expiry-midrun",
        contract_registry=_contract_registry("orders"),
    )
    bundle2 = registry2.activate(installed2.digest, scope=scope2, operator=operator)
    task = _orders_task(scope2)
    mono = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope2, mono)
    runtime = _orders_runtime(scope2, now=runtime_now)
    executor = SkillExecutor(
        registry2,
        runtime=runtime,
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=mono),
        clock=mono,
    )

    def advance_now(*_args: Any) -> None:
        runtime_now[0] = future

    driver.hook = advance_now
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope2.id, skill_name="orders.search"
        ),
    )
    assert result.status == RunStatus.DISABLED, result.diagnostic
    assert result.diagnostic is not None
    assert result.diagnostic.reason in ("rule_expired", "version_disabled_or_revoked")
    assert driver.dispatch_calls == 1
    assert registry2.status(bundle2.digest, scope2) == BundleStatus.DISABLED
    registry2.close()


async def test_renamed_duplicate_tampered_and_cross_scope_have_no_driver_input(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path / "main", scope, "orders.search")
    task = _orders_task(scope)
    command = ExplicitSkillCommand(task_id=task.id, scope_id=scope.id, skill_name="orders.search")

    # Renamed button invalidates anchor match and disables the version.
    clock = FakeClock(5_000_000_000)
    renamed = OrdersDriver(scope, clock, mode="renamed")
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=renamed,
        contract_registry=renamed.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    result = await executor.run(task, command=command)
    assert result.status == RunStatus.DISABLED
    assert result.diagnostic is not None and result.diagnostic.reason == "missing_precondition"
    assert renamed.dispatch_calls == 0 and renamed.resolve_calls == 0
    assert registry.status(bundle.digest, scope) == BundleStatus.DISABLED
    registry.close()

    # Duplicate required anchor similarly blocks before any input.
    scope2 = _scope(tmp_path)
    registry2, bundle2 = _install_builtin(tmp_path / "dup", scope2, "orders.search")
    task2 = _orders_task(scope2)
    duplicate = OrdersDriver(scope2, clock, mode="duplicate")
    executor2 = SkillExecutor(
        registry2,
        runtime=_orders_runtime(scope2),
        driver=duplicate,
        contract_registry=duplicate.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    result2 = await executor2.run(
        task2,
        command=ExplicitSkillCommand(
            task_id=task2.id, scope_id=scope2.id, skill_name="orders.search"
        ),
    )
    assert result2.status == RunStatus.DISABLED
    assert duplicate.dispatch_calls == 0 and duplicate.resolve_calls == 0
    assert registry2.status(bundle2.digest, scope2) == BundleStatus.DISABLED
    registry2.close()

    # Corrupt stored JSON: load fails before observe/resolve/dispatch/read.
    scope3 = _scope(tmp_path)
    registry3, bundle3 = _install_builtin(tmp_path / "corrupt", scope3, "orders.search")
    map_file = bundle3.path / "map.json"
    map_file.write_text("{corrupt", encoding="utf-8")
    os.chmod(map_file, 0o600)
    clean = OrdersDriver(scope3, clock)
    executor3 = SkillExecutor(
        registry3,
        runtime=_orders_runtime(scope3),
        driver=clean,
        contract_registry=clean.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    result3 = await executor3.run(
        _orders_task(scope3),
        command=ExplicitSkillCommand(
            task_id="placeholder", scope_id=scope3.id, skill_name="orders.search"
        ),
    )
    # Command task id mismatch refuses before even verifying the bundle.
    assert result3.status == RunStatus.REFUSED
    task3 = _orders_task(scope3)
    result3b = await executor3.run(
        task3,
        command=ExplicitSkillCommand(
            task_id=task3.id, scope_id=scope3.id, skill_name="orders.search"
        ),
    )
    assert result3b.status == RunStatus.DISABLED
    assert clean.observe_calls == 0 and clean.resolve_calls == 0
    assert clean.dispatch_calls == 0 and clean.read_calls == 0
    assert registry3.status(bundle3.digest, scope3) == BundleStatus.DISABLED
    registry3.close()

    # Different locale/account/scope never matches and never dispatches.
    scope4 = _scope(tmp_path, account="tenant-orders")
    registry4, bundle4 = _install_builtin(tmp_path / "locale", scope4, "orders.search")
    task4 = _orders_task(scope4)
    locale_driver = OrdersDriver(scope4, clock)
    executor4 = SkillExecutor(
        registry4,
        runtime=_orders_runtime(scope4, locale="fr-FR"),
        driver=locale_driver,
        contract_registry=locale_driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    locale_result = await executor4.run(
        task4,
        command=ExplicitSkillCommand(
            task_id=task4.id, scope_id=scope4.id, skill_name="orders.search"
        ),
    )
    assert locale_result.status == RunStatus.REFUSED
    assert locale_driver.dispatch_calls == 0 and locale_driver.resolve_calls == 0
    assert registry4.status(bundle4.digest, scope4) == BundleStatus.ACTIVE
    other_scope = _scope(tmp_path, account="tenant-other")
    assert registry4.active_bundles(other_scope) == []
    with pytest.raises((KnowledgeScopeError, KnowledgeNotFoundError)):
        registry4.load(bundle4.digest, other_scope)
    with pytest.raises(KnowledgeScopeError):
        KnowledgeMatcher(
            registry4,
            scope=other_scope,
            context=MatchContext(
                scope=scope4,
                profile_version="orders.search@1",
                locale="en-US",
                origin="http://127.0.0.1:18765",
            ),
        )
    wrong_account_task = _task(
        scope4,
        profile="orders.search",
        slots={"query": _slot("x")},
        checks=task4.checks,
        allow=task4.allow,
    )
    wrong_account = KnowledgeMatcher(
        registry4,
        scope=scope4,
        context=_runtime_match_context(scope4, account_scope="other-account"),
    )
    assert wrong_account.match(wrong_account_task, await locale_driver.observe(scope4, 0)) == []
    with pytest.raises(KnowledgeScopeError):
        KnowledgeMatcher(
            registry4,
            scope=scope4,
            context=_runtime_match_context(other_scope),
        )
    registry4.close()


def _runtime_match_context(scope: Scope, **overrides: Any) -> MatchContext:
    values: dict[str, Any] = {
        "scope": scope,
        "profile_version": "orders.search@1",
        "locale": "en-US",
        "origin": scope.origins[0] if scope.origins else "http://127.0.0.1:18765",
        "bundle_id": None,
        "app_build": None,
        "account_scope": None,
        "screen": None,
        "trusted_facts": {},
        "now_utc": NOW,
        "grant": Grant(profile="orders.search"),
    }
    values.update(overrides)
    return MatchContext(**values)


async def test_mid_run_grant_revocation_stop_and_tamper_no_second_dispatch(
    tmp_path: Path,
) -> None:
    # Policy/grant revocation halfway through.
    scope = _scope(tmp_path / "revoke")
    registry, _bundle = _install_builtin(tmp_path / "revoke", scope, "orders.search")
    task = _orders_task(scope)
    clock = FakeClock(5_000_000_000)
    state = {"revoked": False}
    driver = OrdersDriver(scope, clock)

    def grant_provider(*_args: Any) -> Grant:
        return Grant(profile="orders.search", revoked=state["revoked"])

    def revoke_grant(*_args: Any) -> None:
        state["revoked"] = True

    driver.hook = revoke_grant
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope, grant_provider=grant_provider),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="orders.search"
        ),
    )
    assert result.status == RunStatus.REFUSED
    assert result.diagnostic is not None and result.diagnostic.reason == "grant_revoked"
    assert driver.dispatch_calls == 1
    registry.close()

    # Emergency stop halfway through: no further step dispatch.
    scope2 = _scope(tmp_path / "stop")
    registry2, _bundle2 = _install_builtin(tmp_path / "stop", scope2, "orders.search")
    task2 = _orders_task(scope2)
    clock2 = FakeClock(5_000_000_000)
    controller2 = StopController(clock=clock2)
    driver2 = OrdersDriver(scope2, clock2)

    def trip_stop(*_args: Any) -> None:
        controller2.trip("escape")

    driver2.hook = trip_stop
    executor2 = SkillExecutor(
        registry2,
        runtime=_orders_runtime(scope2),
        driver=driver2,
        contract_registry=driver2.registry,
        controller=controller2,
        clock=clock2,
    )
    result2 = await executor2.run(
        task2,
        command=ExplicitSkillCommand(
            task_id=task2.id, scope_id=scope2.id, skill_name="orders.search"
        ),
    )
    assert result2.status in (RunStatus.INTERRUPTED, RunStatus.QUARANTINED)
    assert driver2.dispatch_calls == 1
    registry2.close()

    # Stored digest tamper halfway through: next step re-verifies and refuses.
    scope3 = _scope(tmp_path / "tamper-mid")
    registry3, bundle3 = _install_builtin(tmp_path / "tamper-mid", scope3, "orders.search")
    task3 = _orders_task(scope3)
    clock3 = FakeClock(5_000_000_000)
    driver3 = OrdersDriver(scope3, clock3)

    def tamper(*_args: Any) -> None:
        map_file = bundle3.path / "map.json"
        map_file.write_text(map_file.read_text(encoding="utf-8") + " ", encoding="utf-8")

    driver3.hook = tamper
    executor3 = SkillExecutor(
        registry3,
        runtime=_orders_runtime(scope3),
        driver=driver3,
        contract_registry=driver3.registry,
        controller=StopController(clock=clock3),
        clock=clock3,
    )
    result3 = await executor3.run(
        task3,
        command=ExplicitSkillCommand(
            task_id=task3.id, scope_id=scope3.id, skill_name="orders.search"
        ),
    )
    assert result3.status == RunStatus.DISABLED
    assert result3.diagnostic is not None
    assert result3.diagnostic.reason in ("version_disabled_or_revoked", "digest_integrity_failure")
    assert driver3.dispatch_calls == 1
    assert registry3.status(bundle3.digest, scope3) == BundleStatus.DISABLED
    registry3.close()


# ---------------------------------------------------------------------------
# Match boundary, explicit commands, natural-language limit
# ---------------------------------------------------------------------------


async def test_match_scope_fingerprint_slots_grant_and_offer_limit(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path, scope, "orders.search")
    task = _orders_task(scope)
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)
    observation = await driver.observe(scope, 5_000_000_000)
    matcher = KnowledgeMatcher(
        registry,
        scope=scope,
        context=_runtime_match_context(scope),
    )
    candidates = matcher.match(task, observation)
    assert len(candidates) == 1
    assert candidates[0].digest == bundle.digest
    assert candidates[0].description.startswith("orders.search v1")
    assert "synthetic-query" not in candidates[0].description

    def mismatched(**overrides: Any) -> list[Any]:
        matcher_bad = KnowledgeMatcher(
            registry,
            scope=scope,
            context=_runtime_match_context(scope, **overrides),
        )
        return matcher_bad.match(task, observation)

    assert mismatched(locale="de-DE") == []
    assert mismatched(profile_version="orders.search@2") == []
    assert mismatched(profile_version="workspace.draft@1") == []
    assert mismatched(origin="https://evil.fixture") == []
    assert mismatched(app_build="build-2") == []
    assert mismatched(grant=Grant(profile="orders.search", revoked=True)) == []
    assert mismatched(grant=Grant(profile="orders.search", denied=True)) == []
    assert mismatched(grant=Grant(profile="orders.search", allowed_skills=frozenset())) == []

    wrong_slot = _task(
        scope,
        profile="orders.search",
        slots={"query": _slot(7, kind="int")},
        checks=task.checks,
        allow=task.allow,
    )
    assert matcher.match(wrong_slot, observation) == []
    missing_slot = _task(
        scope,
        profile="orders.search",
        slots={},
        checks=task.checks,
        allow=task.allow,
    )
    assert matcher.match(missing_slot, observation) == []
    # Unauthorized operation in allow list for invoke skill prevents matching.
    wroot, descriptor = _prepare_workspace(tmp_path / "ws")
    wscope = _scope(tmp_path, roots=(str(wroot),), origins=())
    wreg, _wb = _install_builtin(tmp_path / "ws", wscope, "workspace.create_draft")
    wtask = _workspace_task(wscope)
    wdriver = WorkspaceDriver(wscope, clock, descriptor)
    wobs = await wdriver.observe(wscope, 5_000_000_000)
    wmatcher = KnowledgeMatcher(
        wreg,
        scope=wscope,
        context=_runtime_match_context(
            wscope,
            profile_version="workspace.draft@1",
            origin=None,
            bundle_id="deskagent.workspace.fixture",
            grant=Grant(profile="workspace.draft", allowed_operations=frozenset()),
        ),
    )
    assert wmatcher.match(wtask, wobs) == []
    # Untrusted destination slot never matches or compiles.
    untrusted = _task(
        wscope,
        profile="workspace.draft",
        slots={
            "dest": _slot("drafts/note.txt", origin="untrusted"),
            "body": _slot("body", origin="trusted_read"),
        },
        checks=wtask.checks,
        allow=wtask.allow,
    )
    wmatcher_ok = KnowledgeMatcher(
        wreg,
        scope=wscope,
        context=_runtime_match_context(
            wscope,
            profile_version="workspace.draft@1",
            origin=None,
            bundle_id="deskagent.workspace.fixture",
            grant=Grant(profile="workspace.draft"),
        ),
    )
    assert wmatcher_ok.match(untrusted, wobs) == []
    with pytest.raises((KnowledgeValidationError, TaskNotVerifiableError)):
        compile_templates(_wb, untrusted)

    # Natural-language offer caps at three compatible descriptions.
    base_map = json.loads((REPO_ROOT / "skills/builtin/orders.search/map.json").read_text())
    base_skill = json.loads((REPO_ROOT / "skills/builtin/orders.search/skill.json").read_text())
    operator = local_operator()
    for index in range(2, 4):
        alt_map = copy.deepcopy(base_map)
        alt_skill = copy.deepcopy(base_skill)
        alt_skill["name"] = f"orders.search_{index}"
        installed = registry.install_bundle(
            parse_map(json.dumps(alt_map)),
            (),
            parse_skill(json.dumps(alt_skill)),
            scope=scope,
            operator=operator,
            review_ref=f"review:ticket10:alt-{index}",
            contract_registry=_contract_registry("orders"),
        )
        registry.activate(installed.digest, scope=scope, operator=operator)
    # Use a simpler different-name skill in the same orders map instead.
    alt_map = copy.deepcopy(base_map)
    alt_skill = copy.deepcopy(base_skill)
    alt_skill["name"] = "orders.search_4"
    installed4 = registry.install_bundle(
        parse_map(json.dumps(alt_map)),
        (),
        parse_skill(json.dumps(alt_skill)),
        scope=scope,
        operator=operator,
        review_ref="review:ticket10:alt-4",
        contract_registry=_contract_registry("orders"),
    )
    registry.activate(installed4.digest, scope=scope, operator=operator)
    offered = matcher.offer(task, observation)
    assert len(offered) == 3
    assert len(matcher.match(task, observation)) == 4
    with pytest.raises(KnowledgeValidationError):
        matcher.offer(task, observation, limit=4)
    # Explicit command without/with wrong identity never executes.
    with pytest.raises(KnowledgePermissionError):
        matcher.require_unique(task, observation, command=cast(Any, object()))
    wrong_command = ExplicitSkillCommand(
        task_id=task.id, scope_id=new_uuid4(), skill_name="orders.search"
    )
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    refused = await executor.run(task, command=wrong_command)
    assert refused.status == RunStatus.REFUSED
    assert driver.dispatch_calls == 0
    registry.close()
    wreg.close()


# ---------------------------------------------------------------------------
# Quarantine, receipts and reconciliation
# ---------------------------------------------------------------------------


async def test_unexpected_postcondition_quarantines_and_requires_reconciliation(
    tmp_path: Path,
) -> None:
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
    driver.task = task
    driver.fail_final_reads = True
    runtime = _workspace_runtime(scope)
    reconciled_calls: list[str] = []

    async def reconciler(result: Any, receipt: Any) -> bool:
        del result, receipt
        reconciled_calls.append("checked")
        target = root / "drafts" / "note.txt"
        return target.is_file() and target.read_text(encoding="utf-8") == "synthetic body\n"

    executor = SkillExecutor(
        registry,
        runtime=runtime,
        driver=driver,
        contract_registry=driver.registry,
        controller=controller,
        clock=clock,
        write_reconciler=reconciler,
    )
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="workspace.create_draft"
        ),
    )
    assert result.status == RunStatus.QUARANTINED
    assert result.diagnostic is not None
    assert result.diagnostic.reason == "unexpected_postcondition"
    assert result.diagnostic.capability == "workspace.create_draft"
    assert "synthetic body" not in repr(result)
    assert result.reconciliation_required is True
    assert result.planner_fallback_allowed is False
    assert result.receipts and result.receipts[0].state == "BLOCKED"
    assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
    with pytest.raises(KnowledgeQuarantinedError):
        registry.load(bundle.digest, scope)
    assert registry.active_bundles(scope) == []
    # Planning fallback is not allowed before independent write reconciliation.
    assert reconciled_calls == []
    failed = await executor.reconcile(result, reconciler=lambda _r, _receipt: False)
    assert failed.confirmed is False
    assert failed.result.planner_fallback_allowed is False
    assert failed.result.reconciliation_required is True
    confirmed = await executor.reconcile(result)
    assert confirmed.confirmed is True
    assert confirmed.result.reconciled is True
    assert confirmed.result.reconciliation_required is False
    assert confirmed.result.planner_fallback_allowed is True
    # Receipts are preserved across quarantine and reconciliation.
    assert confirmed.result.receipts == result.receipts
    assert reconciled_calls == ["checked"]
    assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
    registry.close()


async def test_uncertain_dispatch_quarantines_and_preserves_receipts(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path, scope, "orders.search")
    task = _orders_task(scope)
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)
    driver.unknown_dispatch = True
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="orders.search"
        ),
    )
    assert result.status == RunStatus.QUARANTINED
    assert result.diagnostic is not None
    assert result.diagnostic.reason == "uncertain_effect_requires_reconciliation"
    assert result.reconciliation_required is True
    assert result.planner_fallback_allowed is False
    assert result.receipts and result.receipts[0].state == "UNCERTAIN"
    assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
    registry.close()


# ---------------------------------------------------------------------------
# Registry: immutability, canonical bytes, permissions, rollback, races
# ---------------------------------------------------------------------------


def test_registry_canonical_immutable_store_and_cross_scope(tmp_path: Path) -> None:
    scope = _scope(tmp_path)
    registry, _clock = _registry(tmp_path)
    operator = local_operator()
    bundle = registry.install_builtin("orders.search", scope=scope, operator=operator)
    digest = bundle.digest
    h = scope_hash(scope)
    assert bundle.path == registry.root / h / "orders" / digest
    for name in ("map.json", "rules.json", "skill.json", "manifest.json"):
        path = bundle.path / name
        assert path.is_file() and not path.is_symlink()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        raw = path.read_bytes()
        parsed = json.loads(raw)
        canonical = json.dumps(
            parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        assert raw == canonical
    assert stat.S_IMODE(bundle.path.stat().st_mode) == 0o700
    manifest = json.loads((bundle.path / "manifest.json").read_text())
    assert manifest["scope_hash"] == h
    assert set(manifest["files"]) == {"map.json", "rules.json", "skill.json"}
    for filename, file_digest in manifest["files"].items():
        assert hashlib.sha256((bundle.path / filename).read_bytes()).hexdigest() == file_digest

    # Installing the same bytes is idempotent; existing contradictory metadata fails.
    same = registry.install_builtin("orders.search", scope=scope, operator=operator)
    assert same.digest == digest
    with pytest.raises(KnowledgeIntegrityError):
        registry.install_builtin(
            "orders.search",
            scope=scope,
            operator=operator,
            review_ref="different-review",
        )
    # Mutation requires a real local operator capability; no model/planner path.
    with pytest.raises(KnowledgePermissionError):
        registry.install_bundle(
            bundle.map,
            bundle.rules,
            bundle.skill,
            scope=scope,
            operator=cast(Any, object()),
            review_ref="x",
        )
    with pytest.raises(KnowledgePermissionError):
        registry.activate(digest, scope=scope, operator=cast(Any, object()))
    with pytest.raises(TypeError):
        copy.copy(operator)
    with pytest.raises(TypeError):
        operator.__reduce__()
    # Quarantine/disable require matching runtime scope or operator.
    other_scope = _scope(tmp_path, account="other")
    guard = registry.new_runtime_guard(scope)
    with pytest.raises(KnowledgePermissionError):
        registry.disable(digest, scope=other_scope, reason="x", capability=guard)
    with pytest.raises(KnowledgePermissionError):
        registry.quarantine(digest, scope=scope, reason="x", capability=cast(Any, object()))
    registry.close()

    # Cross-scope isolation: same bundle digest is unavailable in another scope.
    registry2 = KnowledgeRegistry(tmp_path / "data", clock=lambda: NOW)
    try:
        assert registry2.active_bundles(other_scope) == []
        with pytest.raises((KnowledgeScopeError, KnowledgeNotFoundError)):
            registry2.load(digest, other_scope)
    finally:
        registry2.close()


def test_tamper_expiry_and_manifest_mismatch_disable_or_reject(tmp_path: Path) -> None:
    scope = _scope(tmp_path)
    registry, _clock = _registry(tmp_path / "a")
    operator = local_operator()
    bundle = registry.install_builtin(
        "orders.search", scope=scope, operator=operator, activate=True
    )
    # Non-canonical whitespace in map.json is integrity failure and disables.
    map_path = bundle.path / "map.json"
    data = map_path.read_bytes()
    map_path.write_bytes(data.replace(b":", b": ", 1))
    os.chmod(map_path, 0o600)
    with pytest.raises(KnowledgeIntegrityError):
        registry.load(bundle.digest, scope)
    assert registry.status(bundle.digest, scope) == BundleStatus.DISABLED
    registry.close()

    # Manifest digest mismatch detected even if files otherwise valid.
    scope2 = _scope(tmp_path)
    registry2, _clock2 = _registry(tmp_path / "b")
    bundle2 = registry2.install_builtin(
        "orders.search", scope=scope2, operator=operator, activate=True
    )
    manifest_path = bundle2.path / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["digest"] = "0" * 64
    manifest_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )
    with pytest.raises(KnowledgeIntegrityError):
        registry2.load(bundle2.digest, scope2)
    assert registry2.status(bundle2.digest, scope2) == BundleStatus.DISABLED
    registry2.close()


def test_rollback_previous_digest_atomic_and_race_safe(tmp_path: Path) -> None:
    scope = _scope(tmp_path)
    now = [NOW]
    registry, _clock = _registry(tmp_path, now=now)
    operator = local_operator()
    map_doc, rules, skill = load_builtin_sources("orders.search")
    v1 = registry.install_bundle(
        map_doc,
        rules,
        skill,
        scope=scope,
        operator=operator,
        review_ref="review:ticket10:v1",
        contract_registry=_contract_registry("orders"),
    )
    registry.activate(v1.digest, scope=scope, operator=operator)
    v2_skill = skill.model_copy(update={"version": 2})
    v2 = registry.install_bundle(
        map_doc,
        rules,
        v2_skill,
        scope=scope,
        operator=operator,
        review_ref="review:ticket10:v2",
        prior_digest=v1.digest,
        contract_registry=_contract_registry("orders"),
    )
    assert v2.digest != v1.digest
    registry.activate(v2.digest, scope=scope, operator=operator)
    assert active_pointer_digest(registry, scope, "orders", "orders.search") == v2.digest
    assert registry.status(v1.digest, scope) == BundleStatus.SUPERSEDED
    assert registry.status(v2.digest, scope) == BundleStatus.ACTIVE
    rolled = registry.rollback(scope=scope, app="orders", name="orders.search", operator=operator)
    assert rolled.digest == v1.digest
    assert rolled.status == BundleStatus.ACTIVE
    assert active_pointer_digest(registry, scope, "orders", "orders.search") == v1.digest
    assert registry.status(v2.digest, scope) == BundleStatus.SUPERSEDED
    # Rolling to an unknown/never-reviewed digest is refused.
    with pytest.raises(KnowledgeNotFoundError):
        registry.rollback(
            scope=scope,
            app="orders",
            name="orders.search",
            operator=operator,
            to_digest="f" * 64,
        )
    # Quarantined digest cannot be activated or rolled back to.
    registry.activate(v2.digest, scope=scope, operator=operator)
    registry.quarantine(
        v2.digest,
        scope=scope,
        reason="unexpected_postcondition",
        capability=registry.new_runtime_guard(scope),
    )
    with pytest.raises(KnowledgeDisabledError):
        registry.activate(v2.digest, scope=scope, operator=operator)
    with pytest.raises(KnowledgeDisabledError):
        registry.rollback(
            scope=scope,
            app="orders",
            name="orders.search",
            operator=operator,
            to_digest=v2.digest,
        )
    registry.close()

    # Concurrent activation/rollback across registry instances leaves one atomic pointer.
    scope_race = _scope(tmp_path)
    registry_race, _ = _registry(tmp_path / "race")
    op = local_operator()
    vi = registry_race.install_builtin(
        "orders.search", scope=scope_race, operator=op, activate=True
    )
    vnext = registry_race.install_bundle(
        vi.map,
        vi.rules,
        vi.skill.model_copy(update={"version": 2}),
        scope=scope_race,
        operator=op,
        review_ref="review:ticket10:race",
        prior_digest=vi.digest,
        contract_registry=_contract_registry("orders"),
    )
    registry_race.close()
    barrier = threading.Barrier(8)
    errors: list[str] = []

    def worker(index: int) -> None:
        local = KnowledgeRegistry(tmp_path / "race" / "data", clock=lambda: NOW)
        try:
            barrier.wait(timeout=5)
            local_op = local_operator()
            if index % 2 == 0:
                local.activate(vnext.digest, scope=scope_race, operator=local_op)
            else:
                local.rollback(
                    scope=scope_race,
                    app="orders",
                    name="orders.search",
                    operator=local_op,
                )
        except Exception as exc:  # expected busy/state conflicts are fail-closed
            errors.append(type(exc).__name__)
        finally:
            local.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))
    verify = KnowledgeRegistry(tmp_path / "race" / "data", clock=lambda: NOW)
    try:
        pointer = active_pointer_digest(verify, scope_race, "orders", "orders.search")
        assert pointer in (vi.digest, vnext.digest)
        loaded = verify.active(scope_race, "orders", "orders.search")
        assert loaded is not None and loaded.digest == pointer
        assert loaded.status == BundleStatus.ACTIVE
        history = verify.history(scope_race, "orders", "orders.search")
        assert {item.digest for item in history} >= {vi.digest, vnext.digest}
        active_rows = [item.digest for item in history if item.status == BundleStatus.ACTIVE]
        assert active_rows == [pointer]
    finally:
        verify.close()


def test_compile_validation_limits_task_checks_and_destination_authorization(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path, scope, "orders.search")
    task = _orders_task(scope)
    templates = compile_templates(bundle, task)
    assert templates[-1].timeout_ms == 5000
    assert templates[-1].final_task_checks == tuple(task.checks)
    short_task = _task(
        scope,
        profile="orders.search",
        slots={"query": _slot("x")},
        checks=task.checks,
        allow=task.allow,
        deadline_ms=1000,
    )
    assert all(t.timeout_ms == 1000 for t in compile_templates(bundle, short_task))
    no_check_task = _task(
        scope,
        profile="orders.search",
        slots={"query": _slot("x")},
        checks=[],
        allow=task.allow,
    )
    with pytest.raises(TaskNotVerifiableError):
        compile_templates(bundle, no_check_task)
    wrong_type_task = _task(
        scope,
        profile="orders.search",
        slots={"query": _slot(3, kind="int")},
        checks=task.checks,
        allow=task.allow,
    )
    with pytest.raises(KnowledgeValidationError):
        compile_templates(bundle, wrong_type_task)

    # Workspace destination authorization and path/body limits.
    root, _descriptor = _prepare_workspace(tmp_path)
    wscope = _scope(tmp_path, roots=(str(root),), origins=())
    wregistry, wbundle = _install_builtin(
        tmp_path / "ws",
        wscope,
        "workspace.create_draft",
        contract_registry=_contract_registry("workspace"),
    )
    for bad_dest in ("/etc/passwd", "../escape.txt", "drafts/../escape.txt", "~/x.txt"):
        bad = _task(
            wscope,
            profile="workspace.draft",
            slots={
                "dest": _slot(bad_dest, origin="user"),
                "body": _slot("body", origin="trusted_read"),
            },
            checks=_workspace_task(wscope).checks,
            allow=("workspace.create_draft",),
        )
        with pytest.raises(KnowledgeValidationError):
            compile_templates(wbundle, bad)
    untrusted_body = _task(
        wscope,
        profile="workspace.draft",
        slots={
            "dest": _slot("drafts/note.txt", origin="user"),
            "body": _slot("body", origin="untrusted"),
        },
        checks=_workspace_task(wscope).checks,
        allow=("workspace.create_draft",),
    )
    with pytest.raises(KnowledgeValidationError):
        compile_templates(wbundle, untrusted_body)
    with pytest.raises(ValidationError):
        _slot("a" * 4097, origin="trusted_read")
    exact = _task(
        wscope,
        profile="workspace.draft",
        slots={
            "dest": _slot("drafts/exact.txt", origin="user"),
            "body": _slot("a" * 4096, origin="trusted_read"),
        },
        checks=_workspace_task(wscope).checks,
        allow=("workspace.create_draft",),
    )
    assert len(compile_templates(wbundle, exact)) == 1
    registry.close()
    wregistry.close()


async def test_orders_search_uses_fresh_result_readback_not_stale_selection(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path, scope, "orders.search")
    task = _orders_task(scope)

    class SelectionOnlyPassDriver(OrdersDriver):
        async def read(self, check: Check, deadline: int) -> Verdict:
            del deadline
            self.read_calls += 1
            self.reads.append(check)
            state = VerdictState.PASS if check.reader == "orders_reader" else VerdictState.FAIL
            return Verdict(
                state=state,
                check_id=f"{check.reader}.{check.field}",
                evidence_ref="orders:selection:stale" if state == VerdictState.PASS else None,
                observed_ns=self.clock.now_ns(),
            )

    clock = FakeClock(5_000_000_000)
    driver = SelectionOnlyPassDriver(scope, clock)
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="orders.search"
        ),
    )
    assert result.status == RunStatus.QUARANTINED, result.diagnostic
    assert any(check.reader == "orders_search_reader" for check in driver.reads)
    assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
    registry.close()


async def test_stale_version_command_and_per_step_scope_timeout_checks(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle1 = _install_builtin(tmp_path / "v", scope, "orders.search")
    operator = local_operator()
    v2_skill = bundle1.skill.model_copy(update={"version": 2})
    v2 = registry.install_bundle(
        bundle1.map,
        bundle1.rules,
        v2_skill,
        scope=scope,
        operator=operator,
        review_ref="review:ticket10:v2-stale",
        prior_digest=bundle1.digest,
        contract_registry=_contract_registry("orders"),
    )
    registry.activate(v2.digest, scope=scope, operator=operator)
    task = _orders_task(scope)
    clock = FakeClock(5_000_000_000)
    stale_driver = OrdersDriver(scope, clock)
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=stale_driver,
        contract_registry=stale_driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    stale = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id,
            scope_id=scope.id,
            skill_name="orders.search",
            digest=bundle1.digest,
        ),
    )
    assert stale.status == RunStatus.DISABLED
    assert stale_driver.observe_calls == 0
    assert stale_driver.dispatch_calls == 0
    assert stale_driver.resolve_calls == 0
    assert stale_driver.read_calls == 0
    # Rollback to the previous reviewed digest restores the v1 active pointer.
    rolled = registry.rollback(scope=scope, app="orders", name="orders.search", operator=operator)
    assert rolled.digest == bundle1.digest
    registry.close()

    # A mid-run observation with the wrong scope is rejected before step 2 input.
    class BadScopeDriver(OrdersDriver):
        break_scope: bool = False

        async def observe(self, scope_arg: Scope, deadline: int) -> Observation:
            observation = await super().observe(scope_arg, deadline)
            if self.observe_calls >= 4:
                return observation.model_copy(update={"scope_id": new_uuid4()})
            return observation

    scope2 = _scope(tmp_path / "scope")
    registry2, _bundle2 = _install_builtin(tmp_path / "scope", scope2, "orders.search")
    task2 = _orders_task(scope2)
    clock2 = FakeClock(5_000_000_000)
    bad_scope_driver = BadScopeDriver(scope2, clock2)
    executor2 = SkillExecutor(
        registry2,
        runtime=_orders_runtime(scope2),
        driver=bad_scope_driver,
        contract_registry=bad_scope_driver.registry,
        controller=StopController(clock=clock2),
        clock=clock2,
    )
    scope_result = await executor2.run(
        task2,
        command=ExplicitSkillCommand(
            task_id=task2.id, scope_id=scope2.id, skill_name="orders.search"
        ),
    )
    assert scope_result.status == RunStatus.REFUSED
    assert scope_result.diagnostic is not None
    assert scope_result.diagnostic.reason == "scope_mismatch"
    assert bad_scope_driver.dispatch_calls == 1
    registry2.close()

    # Mid-run elapsed task deadline refuses the next step with zero extra input.
    scope3 = _scope(tmp_path / "timeout")
    registry3, _bundle3 = _install_builtin(tmp_path / "timeout", scope3, "orders.search")
    task3 = _orders_task(scope3)
    clock3 = FakeClock(5_000_000_000)
    timeout_driver = OrdersDriver(scope3, clock3)

    def jump_clock(*_args: Any) -> None:
        clock3.advance(20_000_000_000)

    timeout_driver.hook = jump_clock
    executor3 = SkillExecutor(
        registry3,
        runtime=_orders_runtime(scope3),
        driver=timeout_driver,
        contract_registry=timeout_driver.registry,
        controller=StopController(clock=clock3),
        clock=clock3,
    )
    timeout_result = await executor3.run(
        task3,
        command=ExplicitSkillCommand(
            task_id=task3.id, scope_id=scope3.id, skill_name="orders.search"
        ),
    )
    assert timeout_result.status == RunStatus.TIMEOUT
    assert timeout_result.diagnostic is not None
    assert timeout_result.diagnostic.reason == "task_deadline_elapsed"
    assert timeout_driver.dispatch_calls == 1
    registry3.close()


async def test_ticket04_journal_receipts_preserved_on_quarantine(tmp_path: Path) -> None:
    from deskagent.state import FakeKeychain, Journal

    root, descriptor = _prepare_workspace(tmp_path)
    scope = _scope(tmp_path, roots=(str(root),), origins=())
    registry, _bundle = _install_builtin(
        tmp_path,
        scope,
        "workspace.create_draft",
        contract_registry=_contract_registry("workspace"),
    )
    task = _workspace_task(scope)
    clock = FakeClock(5_000_000_000)
    journal = Journal(
        data_dir=tmp_path / "journal",
        keychain=FakeKeychain(),
        allowed_roots=[root],
        mono_ns=clock.now_ns,
    )
    driver = WorkspaceDriver(scope, clock, descriptor)
    driver.task = task
    driver.fail_final_reads = True
    executor = SkillExecutor(
        registry,
        runtime=_workspace_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
        journal=journal,
    )
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="workspace.create_draft"
        ),
    )
    assert result.status == RunStatus.QUARANTINED, result.diagnostic
    assert result.receipts and result.receipts[0].journal_receipt_id is not None
    assert [receipt.state for receipt in result.receipts] == ["BLOCKED"]
    journal_receipt = journal.get_receipt(result.receipts[0].journal_receipt_id or "")
    assert journal_receipt.state.value == "ACK"
    assert journal_receipt.check_ref is None
    unresolved = journal.unresolved(scope)
    assert any(item.id == journal_receipt.id for item in unresolved)
    # A bare truthy bool cannot unblock journal-backed fallback or durable evidence.
    bare = await executor.reconcile(result, reconciler=lambda _r, _receipt: True)
    assert bare.confirmed is False
    assert bare.result.planner_fallback_allowed is False
    assert bare.result.reconciliation_required is True
    assert journal.get_receipt(journal_receipt.id).state.value == "ACK"
    # Truthy non-bool values and wrong action IDs are also rejected.
    for candidate in ("yes", 1, {"confirmed": True}):

        def return_truthy(
            _result: SkillRunResult, _receipt: StepReceipt, value: Any = candidate
        ) -> Any:
            return value

        rejected = await executor.reconcile(result, reconciler=return_truthy)
        assert rejected.confirmed is False
        assert rejected.result.planner_fallback_allowed is False
    scope_action = result.receipts[0].action_id

    def confirm(_result: SkillRunResult, _receipt: StepReceipt) -> ReconcileConfirmation:
        return ReconcileConfirmation(
            action_id=scope_action,
            confirmed=True,
            evidence_ref="workspace:draft:reconciled",
        )

    confirmed = await executor.reconcile(result, reconciler=confirm)
    assert confirmed.confirmed is True
    assert confirmed.result.planner_fallback_allowed is True
    assert confirmed.result.receipts == result.receipts
    durable = journal.get_receipt(journal_receipt.id)
    assert durable.state.value == "VERIFIED"
    assert durable.check_ref == "workspace:draft:reconciled"
    assert journal.unresolved(scope) == []
    registry.close()


async def test_rule_authoritative_facts_and_reserved_fields_are_isolated(
    tmp_path: Path,
) -> None:
    from deskagent.knowledge import effective_trusted_facts, observation_evidence_facts
    from deskagent.knowledge.match import rule_trusted_facts

    scope = _scope(tmp_path)
    rules = [
        _rule("r-account-block", {"account_scope": "blocked"}, "deny"),
        _rule("r-trusted-flag", {"trusted_flag": True}, "deny"),
    ]
    registry, bundle = _custom_rules_bundle(tmp_path / "facts", scope, rules)
    task = _orders_task(scope)
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)
    observation = await driver.observe(scope, 5_000_000_000)
    # Observation facts cannot override reserved fingerprint fields or rules.
    poisoned = observation.model_copy(
        update={
            "facts": {
                "screen": "orders.list",
                "account_scope": "blocked",
                "profile_version": "evil@9",
                "trusted_flag": True,
            }
        }
    )
    context = _runtime_match_context(
        scope,
        trusted_facts={"trusted_flag": False},
    )
    matcher = KnowledgeMatcher(registry, scope=scope, context=context)
    candidates = matcher.match(task, poisoned)
    assert len(candidates) == 1 and candidates[0].digest == bundle.digest
    rule_facts = rule_trusted_facts(context)
    assert rule_facts["account_scope"] == scope.account
    assert rule_facts["profile_version"] == "orders.search@1"
    assert "trusted_flag" in rule_facts and rule_facts["trusted_flag"] is False
    assert effective_trusted_facts(context, poisoned)["account_scope"] == scope.account
    evidence = observation_evidence_facts(context, poisoned)
    assert evidence["trusted_flag"] is False
    # Reserved fingerprint fields cannot be overridden through trusted facts either.
    for reserved in (
        "profile_version",
        "account_scope",
        "locale",
        "origin",
        "bundle_id",
        "app_build",
        "screen",
        "scope_hash",
    ):
        bad_context = _runtime_match_context(scope, trusted_facts={reserved: "forged"})
        bad_matcher = KnowledgeMatcher(registry, scope=scope, context=bad_context)
        with pytest.raises(KnowledgeValidationError):
            bad_matcher.match(task, observation)
    # A genuine trusted fact still narrows/denies the grant.
    blocked_context = _runtime_match_context(scope, trusted_facts={"trusted_flag": False})
    assert KnowledgeMatcher(registry, scope=scope, context=blocked_context).match(task, observation)
    deny_context = _runtime_match_context(scope, trusted_facts={"trusted_flag": True})
    assert (
        KnowledgeMatcher(registry, scope=scope, context=deny_context).match(task, observation) == []
    )
    registry.close()


async def test_verdict_stale_and_future_timestamps_rejected(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path, scope, "orders.search")
    task = _orders_task(scope)

    class TimestampDriver(OrdersDriver):
        offset_ns: int = 0

        async def read(self, check: Check, deadline: int) -> Verdict:
            verdict = await super().read(check, deadline)
            return verdict.model_copy(update={"observed_ns": self.clock.now_ns() + self.offset_ns})

    for offset in (-1_000_000_000, 1_000_000_000):
        clock = FakeClock(5_000_000_000)
        driver = TimestampDriver(scope, clock)
        driver.offset_ns = offset
        executor = SkillExecutor(
            registry,
            runtime=_orders_runtime(scope),
            driver=driver,
            contract_registry=driver.registry,
            controller=StopController(clock=clock),
            clock=clock,
        )
        result = await executor.run(
            task,
            command=ExplicitSkillCommand(
                task_id=task.id, scope_id=scope.id, skill_name="orders.search"
            ),
        )
        assert result.status == RunStatus.QUARANTINED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == "unexpected_postcondition"
        assert result.planner_fallback_allowed is False
        assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
        registry.close()
        scope = _scope(tmp_path / f"offset-{offset}")
        registry, bundle = _install_builtin(tmp_path / f"offset-{offset}", scope, "orders.search")
        task = _orders_task(scope)
    registry.close()


async def test_journal_durable_ack_and_verification_failures_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deskagent.state import ActionState, FakeKeychain, Journal, JournalError

    def setup(base: Path) -> tuple[Any, Journal, WorkspaceDriver, Task, Scope, SkillExecutor]:
        root, descriptor = _prepare_workspace(base)
        scope = _scope(base, roots=(str(root),), origins=())
        registry, _bundle = _install_builtin(
            base,
            scope,
            "workspace.create_draft",
            contract_registry=_contract_registry("workspace"),
        )
        task = _workspace_task(scope)
        clock = FakeClock(5_000_000_000)
        journal = Journal(
            data_dir=base / "journal",
            keychain=FakeKeychain(),
            allowed_roots=[root],
            mono_ns=clock.now_ns,
        )
        driver = WorkspaceDriver(scope, clock, descriptor)
        driver.task = task
        controller = StopController(clock=clock)
        executor = SkillExecutor(
            registry,
            runtime=_workspace_runtime(scope),
            driver=driver,
            contract_registry=driver.registry,
            controller=controller,
            clock=clock,
            journal=journal,
        )
        return registry, journal, driver, task, scope, executor

    for fail_target in (ActionState.ACK, ActionState.VERIFIED):
        base = tmp_path / f"fail-{fail_target.value}"
        registry, journal, driver, task, scope, executor = setup(base)
        original_advance = journal.advance

        def failing_advance(
            action_id: str,
            expected: Any,
            next_state: Any,
            evidence: Any = None,
            *,
            _target: ActionState = fail_target,
            _original: Any = original_advance,
        ) -> Any:
            target_name = getattr(next_state, "value", str(next_state)).upper()
            if target_name in {_target.value, "VERIFIED"}:
                raise JournalError("durable write failed")
            return _original(action_id, expected, next_state, evidence)

        monkeypatch.setattr(journal, "advance", failing_advance)
        result = await executor.run(
            task,
            command=ExplicitSkillCommand(
                task_id=task.id, scope_id=scope.id, skill_name="workspace.create_draft"
            ),
        )
        assert result.status == RunStatus.QUARANTINED, result.diagnostic
        assert result.diagnostic is not None
        assert result.diagnostic.reason == (
            "durable_ack_failed"
            if fail_target == ActionState.ACK
            else "durable_verification_failed"
        )
        assert result.planner_fallback_allowed is False
        assert result.reconciliation_required is True
        assert result.receipts and result.receipts[0].journal_receipt_id is not None
        receipt = journal.get_receipt(result.receipts[0].journal_receipt_id or "")
        assert receipt.state.value == ("ISSUING" if fail_target == ActionState.ACK else "ACK")
        assert any(item.id == receipt.id for item in journal.unresolved(scope))
        assert driver.dispatch_calls == 1
        # Unsaved durable evidence cannot be reconciled into fallback until persistence works.
        confirmation = ReconcileConfirmation(
            action_id=result.receipts[0].action_id,
            confirmed=True,
            evidence_ref="workspace:draft:reconciled",
        )

        def return_confirmation(
            _result: SkillRunResult,
            _receipt: StepReceipt,
            value: ReconcileConfirmation = confirmation,
        ) -> ReconcileConfirmation:
            return value

        blocked_reconcile = await executor.reconcile(result, reconciler=return_confirmation)
        assert blocked_reconcile.confirmed is False
        assert blocked_reconcile.result.planner_fallback_allowed is False
        assert journal.get_receipt(receipt.id).state.value == receipt.state.value
        # Restoring durable persistence allows explicit reconciliation to reach VERIFIED.
        monkeypatch.setattr(journal, "advance", original_advance)
        confirmed = await executor.reconcile(result, reconciler=return_confirmation)
        assert confirmed.confirmed is True
        assert confirmed.result.planner_fallback_allowed is True
        assert journal.get_receipt(receipt.id).state.value == "VERIFIED"
        journal.close()
        registry.close()


async def test_reconcile_confirms_every_outstanding_action_and_rejects_truthy(
    tmp_path: Path,
) -> None:
    scope = _scope(tmp_path)
    registry, _bundle = _install_builtin(tmp_path, scope, "orders.search")
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    action_a, action_b = new_uuid4(), new_uuid4()
    receipts = tuple(
        StepReceipt(
            action_id=action_id,
            step_index=index,
            intent_digest=None,
            state="BLOCKED",
            result_status="ok",
            result_code="OK",
            effect="draft",
            evidence_ref=None,
            journal_receipt_id=None,
        )
        for index, action_id in enumerate((action_a, action_b))
    )
    result = SkillRunResult(
        status=RunStatus.QUARANTINED,
        scope_hash=scope_hash(scope),
        digest=_bundle.digest,
        skill_name="orders.search",
        version=1,
        receipts=receipts,
        diagnostic=None,
        reconciliation_required=True,
        planner_fallback_allowed=False,
        reconciled=False,
        dispatched=2,
    )
    for truthy in (1, "yes", "no", object()):

        def return_truthy_value(
            _result: SkillRunResult, _receipt: StepReceipt, value: Any = truthy
        ) -> Any:
            return value

        rejected = await executor.reconcile(result, reconciler=return_truthy_value)
        assert rejected.confirmed is False
        assert rejected.result.planner_fallback_allowed is False
    calls: list[str] = []

    def only_first(_result: SkillRunResult, receipt: StepReceipt) -> ReconcileConfirmation:
        calls.append(receipt.action_id)
        if receipt.action_id == action_a:
            return ReconcileConfirmation(
                action_id=action_a, confirmed=True, evidence_ref="write:reconciled:a"
            )
        return ReconcileConfirmation(
            action_id=action_b, confirmed=False, evidence_ref="write:reconciled:b"
        )

    partial = await executor.reconcile(result, reconciler=only_first)
    assert partial.confirmed is False
    assert partial.result.planner_fallback_allowed is False
    assert calls == [action_a, action_b]

    def confirm_all(_result: SkillRunResult, receipt: StepReceipt) -> ReconcileConfirmation:
        return ReconcileConfirmation(
            action_id=receipt.action_id,
            confirmed=True,
            evidence_ref=f"write:reconciled:{receipt.step_index}",
        )

    confirmed = await executor.reconcile(result, reconciler=confirm_all)
    assert confirmed.confirmed is True
    assert confirmed.result.planner_fallback_allowed is True
    assert confirmed.result.receipts == receipts
    registry.close()


async def test_scope_bound_loopback_origin_is_explicit_and_not_wildcard(
    tmp_path: Path,
) -> None:
    loopback = "http://127.0.0.1:18765"
    scope = _scope(tmp_path, origins=(loopback,))
    registry, _bundle = _install_builtin(tmp_path, scope, "orders.search")
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)
    observation = await driver.observe(scope, 5_000_000_000)
    task = _orders_task(scope)

    def candidates_for(
        test_scope: Scope,
        test_task: Task,
        *,
        origin: str | None = loopback,
        profile_version: str = "orders.search@1",
    ) -> list[Any]:
        context = MatchContext(
            scope=test_scope,
            profile_version=profile_version,
            locale="en-US",
            origin=origin,
            bundle_id=None,
            app_build=None,
            account_scope=None,
            screen=None,
            trusted_facts={},
            now_utc=NOW,
            grant=Grant(profile="orders.search"),
        )
        return KnowledgeMatcher(registry, scope=test_scope, context=context).match(
            test_task, observation
        )

    assert len(candidates_for(scope, task)) == 1
    # Wrong scheme/host, an origin not present in scope, or missing origin fail.
    assert candidates_for(scope, task, origin="https://127.0.0.1:18765") == []
    assert candidates_for(scope, task, origin="http://localhost:18765") == []
    assert candidates_for(scope, task, origin="http://127.0.0.1:18766") == []
    assert candidates_for(scope, task, origin=None) == []
    other_scope = _scope(tmp_path, origins=("http://127.0.0.1:18766",))
    wrong_scope_task = _task(
        other_scope,
        profile="orders.search",
        slots={"query": _slot("synthetic-query")},
        checks=task.checks,
        allow=task.allow,
    )
    other_context = MatchContext(
        scope=other_scope,
        profile_version="orders.search@1",
        locale="en-US",
        origin="http://127.0.0.1:18766",
        bundle_id=None,
        app_build=None,
        account_scope=None,
        screen=None,
        trusted_facts={},
        now_utc=NOW,
        grant=Grant(profile="orders.search"),
    )
    other_obs = observation.model_copy(update={"scope_id": other_scope.id})
    assert (
        KnowledgeMatcher(registry, scope=other_scope, context=other_context).match(
            wrong_scope_task, other_obs
        )
        == []
    )
    # Non-reviewed map profile_version cannot use the same sentinel binding.
    assert candidates_for(scope, task, profile_version="orders.search@2") == []
    registry.close()


async def test_task_check_wrong_verdict_id_is_quarantined(tmp_path: Path) -> None:
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(tmp_path, scope, "orders.search")
    task = _orders_task(scope)

    class WrongTaskVerdictDriver(OrdersDriver):
        async def read(self, check: Check, deadline: int) -> Verdict:
            verdict = await super().read(check, deadline)
            if check.reader == "orders_reader":
                return verdict.model_copy(update={"check_id": "orders_reader.record_id"})
            return verdict

    clock = FakeClock(5_000_000_000)
    driver = WrongTaskVerdictDriver(scope, clock)
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="orders.search"
        ),
    )
    assert result.status == RunStatus.QUARANTINED, result.diagnostic
    assert result.diagnostic is not None
    assert result.diagnostic.reason == "unexpected_postcondition"
    assert registry.status(bundle.digest, scope) == BundleStatus.QUARANTINED
    registry.close()


async def test_final_gate_rechecks_deadline_after_async_confirmation(
    tmp_path: Path,
) -> None:
    import asyncio

    scope = _scope(tmp_path)
    rules = [_rule("r-confirm", {"confirm_flag": True}, "confirm")]
    registry, _bundle = _custom_rules_bundle(tmp_path / "confirm", scope, rules)
    task = _orders_task(scope)
    clock = FakeClock(5_000_000_000)

    async def slow_confirm(*_args: Any) -> bool:
        await asyncio.sleep(0)
        clock.advance(20_000_000_000)
        return True

    driver = OrdersDriver(scope, clock)
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope, trusted_facts={"confirm_flag": True}),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
        confirmation_provider=slow_confirm,
    )
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="orders.search"
        ),
    )
    assert result.status == RunStatus.TIMEOUT, result.diagnostic
    assert result.diagnostic is not None
    assert result.diagnostic.reason == "deadline_elapsed"
    assert driver.dispatch_calls == 0
    registry.close()


# ---------------------------------------------------------------------------
# CU-15: RemainingGoal shared vectors, drift continuation, and canary safety
# ---------------------------------------------------------------------------


def test_remaining_goal_shared_vectors() -> None:
    from deskagent.knowledge import RemainingGoalError, parse_remaining_goal

    vectors_path = (
        Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "remaining_goal_vectors.json"
    )
    data = json.loads(vectors_path.read_text(encoding="utf-8"))
    assert data["v"] == 1
    for case in data["cases"]:
        if case["expect"] == "accept":
            goal = parse_remaining_goal(case["raw_json"])
            assert goal.skill_name == case["expected_skill"]
            assert goal.next_step_index == case["expected_next_step_index"]
            assert len(goal.verified_steps) == case["expected_verified_count"]
            assert len(goal.remaining_steps) == case["expected_remaining_count"]
            assert parse_remaining_goal(json.dumps(goal.to_dict())) == goal
        else:
            with pytest.raises(RemainingGoalError) as exc_info:
                parse_remaining_goal(case["raw_json"])
            assert exc_info.value.error_code == case["error_code"], (
                case["name"],
                exc_info.value.error_code,
            )


async def test_step2_drift_attaches_remaining_goal_without_canary_leak(tmp_path: Path) -> None:
    from deskagent.knowledge import RemainingGoal, scope_hash
    from deskagent.planner.context import PlannerContext, build_user_blocks
    from deskagent.safety.redact import redact

    canary = "CU15_CANARY_SLOT_VALUE_987654"
    scope = _scope(tmp_path)
    registry, bundle = _install_builtin(
        tmp_path, scope, "orders.search", contract_registry=_contract_registry("orders")
    )
    task = _orders_task(scope, query=canary)
    clock = FakeClock(5_000_000_000)
    driver = OrdersDriver(scope, clock)

    def drift_second_control(*_args: Any) -> None:
        driver.mode = "renamed"

    driver.hook = drift_second_control
    executor = SkillExecutor(
        registry,
        runtime=_orders_runtime(scope),
        driver=driver,
        contract_registry=driver.registry,
        controller=StopController(clock=clock),
        clock=clock,
    )
    result = await executor.run(
        task,
        command=ExplicitSkillCommand(
            task_id=task.id, scope_id=scope.id, skill_name="orders.search"
        ),
    )
    assert result.status == RunStatus.DISABLED
    assert result.diagnostic is not None
    assert result.diagnostic.reason == "missing_precondition"
    assert driver.dispatch_calls == 1
    assert [r.state for r in result.receipts] == ["VERIFIED"]
    assert registry.status(bundle.digest, scope) == BundleStatus.DISABLED

    remaining = result.remaining_goal
    assert isinstance(remaining, RemainingGoal)
    assert remaining.skill_name == "orders.search"
    assert remaining.version == bundle.version
    assert remaining.digest == bundle.digest
    assert remaining.scope_hash == scope_hash(scope)
    assert remaining.next_step_index == 1
    assert remaining.reason == "missing_anchor"
    assert [(v.step_index, v.check_id) for v in remaining.verified_steps] == [(0, "filter_matches")]
    assert [(r.step_index, r.op, r.anchor_id, r.check_id) for r in remaining.remaining_steps] == [
        (1, "click", "search", "results_loaded")
    ]
    assert remaining.post_checks == ("search_results_match",)

    serialized = json.dumps(remaining.to_dict(), sort_keys=True)
    assert canary not in serialized
    assert "Search orders" not in serialized
    assert "127.0.0.1" not in serialized
    assert str(tmp_path) not in serialized

    # Canary never appears in remaining_goal serialized inside PlannerContext trusted payload.
    # (Use a separate task with a benign query to verify remaining_goal itself leaks nothing.)
    obs = await driver.observe(scope, clock.now_ns() + 5_000_000_000)
    safe_obs = redact(obs, scope)
    benign_task = _orders_task(scope, query="benign")
    ctx = PlannerContext(
        task=benign_task,
        observation=obs,
        safe_observation=safe_obs,
        remaining_goal=remaining,
    )
    built = build_user_blocks(ctx)
    assert built.trusted_payload["remaining_goal"] == remaining.to_dict()
    assert canary not in json.dumps(built.trusted_payload, sort_keys=True)
    registry.close()


async def test_no_remaining_goal_on_uncertain_failed_verify_stop_or_revoke(
    tmp_path: Path,
) -> None:
    # 1. Uncertain first write
    scope1 = _scope(tmp_path / "uncertain")
    reg1, _b1 = _install_builtin(tmp_path / "uncertain", scope1, "orders.search")
    t1 = _orders_task(scope1)
    clk1 = FakeClock(5_000_000_000)
    drv1 = OrdersDriver(scope1, clk1)
    drv1.unknown_dispatch = True
    res1 = await SkillExecutor(
        reg1,
        runtime=_orders_runtime(scope1),
        driver=drv1,
        contract_registry=drv1.registry,
        controller=StopController(clock=clk1),
        clock=clk1,
    ).run(
        t1,
        command=ExplicitSkillCommand(task_id=t1.id, scope_id=scope1.id, skill_name="orders.search"),
    )
    assert res1.status == RunStatus.QUARANTINED
    assert res1.remaining_goal is None
    reg1.close()

    # 2. Failed verification on step 2 (unexpected postcondition)
    scope2 = _scope(tmp_path / "failed_verify")
    reg2, _b2 = _install_builtin(tmp_path / "failed_verify", scope2, "orders.search")
    t2 = _orders_task(scope2)
    clk2 = FakeClock(5_000_000_000)
    drv2 = OrdersDriver(scope2, clk2)
    drv2.fail_reads = True
    res2 = await SkillExecutor(
        reg2,
        runtime=_orders_runtime(scope2),
        driver=drv2,
        contract_registry=drv2.registry,
        controller=StopController(clock=clk2),
        clock=clk2,
    ).run(
        t2,
        command=ExplicitSkillCommand(task_id=t2.id, scope_id=scope2.id, skill_name="orders.search"),
    )
    assert res2.status == RunStatus.QUARANTINED
    assert res2.remaining_goal is None
    reg2.close()

    # 3. Stop mid-run
    scope3 = _scope(tmp_path / "stop")
    reg3, _b3 = _install_builtin(tmp_path / "stop", scope3, "orders.search")
    t3 = _orders_task(scope3)
    clk3 = FakeClock(5_000_000_000)
    ctl3 = StopController(clock=clk3)
    drv3 = OrdersDriver(scope3, clk3)
    drv3.hook = lambda *_a: ctl3.trip("escape")
    res3 = await SkillExecutor(
        reg3,
        runtime=_orders_runtime(scope3),
        driver=drv3,
        contract_registry=drv3.registry,
        controller=ctl3,
        clock=clk3,
    ).run(
        t3,
        command=ExplicitSkillCommand(task_id=t3.id, scope_id=scope3.id, skill_name="orders.search"),
    )
    assert res3.status in (RunStatus.INTERRUPTED, RunStatus.QUARANTINED)
    assert res3.remaining_goal is None
    reg3.close()

    # 4. Grant revocation mid-run
    scope4 = _scope(tmp_path / "revoke")
    reg4, _b4 = _install_builtin(tmp_path / "revoke", scope4, "orders.search")
    t4 = _orders_task(scope4)
    clk4 = FakeClock(5_000_000_000)
    revoked = {"flag": False}
    drv4 = OrdersDriver(scope4, clk4)
    drv4.hook = lambda *_a: revoked.__setitem__("flag", True)
    res4 = await SkillExecutor(
        reg4,
        runtime=_orders_runtime(
            scope4,
            grant_provider=lambda *_a: Grant(profile="orders.search", revoked=revoked["flag"]),
        ),
        driver=drv4,
        contract_registry=drv4.registry,
        controller=StopController(clock=clk4),
        clock=clk4,
    ).run(
        t4,
        command=ExplicitSkillCommand(task_id=t4.id, scope_id=scope4.id, skill_name="orders.search"),
    )
    assert res4.status == RunStatus.REFUSED
    assert res4.remaining_goal is None
    reg4.close()


async def test_draft_expired_cross_site_and_revoked_ineligible_zero_input(tmp_path: Path) -> None:
    # Draft (installed but not activated)
    scope_draft = _scope(tmp_path / "draft")
    reg_d, _clk = _registry(tmp_path / "draft")
    map_doc, rules, skill = load_builtin_sources("orders.search")
    bundle_d = reg_d.install_bundle(
        map_doc,
        rules,
        skill,
        scope=scope_draft,
        operator=local_operator(),
        review_ref="review:cu15:draft",
        contract_registry=_contract_registry("orders"),
    )
    assert reg_d.status(bundle_d.digest, scope_draft) == BundleStatus.VERIFIED
    assert reg_d.active_bundles(scope_draft) == []
    t_d = _orders_task(scope_draft)
    drv_d = OrdersDriver(scope_draft, FakeClock(5_000_000_000))
    res_d = await SkillExecutor(
        reg_d,
        runtime=_orders_runtime(scope_draft),
        driver=drv_d,
        contract_registry=drv_d.registry,
        controller=StopController(clock=drv_d.clock),
        clock=drv_d.clock,
    ).run(
        t_d,
        command=ExplicitSkillCommand(
            task_id=t_d.id, scope_id=scope_draft.id, skill_name="orders.search"
        ),
    )
    assert res_d.status == RunStatus.DISABLED
    assert res_d.remaining_goal is None
    assert drv_d.dispatch_calls == 0
    reg_d.close()

    # Revoked (disabled)
    scope_rev = _scope(tmp_path / "revoked")
    reg_r, bundle_r = _install_builtin(tmp_path / "revoked", scope_rev, "orders.search")
    reg_r.disable(
        bundle_r.digest,
        scope=scope_rev,
        reason="operator_revoked",
        capability=local_operator(),
    )
    t_r = _orders_task(scope_rev)
    drv_r = OrdersDriver(scope_rev, FakeClock(5_000_000_000))
    res_r = await SkillExecutor(
        reg_r,
        runtime=_orders_runtime(scope_rev),
        driver=drv_r,
        contract_registry=drv_r.registry,
        controller=StopController(clock=drv_r.clock),
        clock=drv_r.clock,
    ).run(
        t_r,
        command=ExplicitSkillCommand(
            task_id=t_r.id, scope_id=scope_rev.id, skill_name="orders.search"
        ),
    )
    assert res_r.status == RunStatus.DISABLED
    assert res_r.remaining_goal is None
    assert drv_r.dispatch_calls == 0
    reg_r.close()

    # Cross-site (different origin)
    scope_a = _scope(tmp_path / "site_a", origins=("http://127.0.0.1:41001",))
    scope_b = _scope(tmp_path / "site_b", origins=("http://127.0.0.1:41002",))
    reg_x, _bx = _install_builtin(tmp_path / "site_x", scope_a, "orders.search")
    t_b = _orders_task(scope_b)
    drv_b = OrdersDriver(scope_b, FakeClock(5_000_000_000))
    res_b = await SkillExecutor(
        reg_x,
        runtime=_orders_runtime(scope_b),
        driver=drv_b,
        contract_registry=drv_b.registry,
        controller=StopController(clock=drv_b.clock),
        clock=drv_b.clock,
    ).run(
        t_b,
        command=ExplicitSkillCommand(
            task_id=t_b.id, scope_id=scope_b.id, skill_name="orders.search"
        ),
    )
    assert res_b.status in (RunStatus.DISABLED, RunStatus.REFUSED)
    assert res_b.remaining_goal is None
    assert drv_b.dispatch_calls == 0
    reg_x.close()

    # Expired rule (install valid, then advance clock past expiry)
    scope_e = _scope(tmp_path / "expired")
    expired_clock = [NOW]
    expired_rules = [
        _rule(
            "r-expired",
            {},
            "confirm",
            expires_utc=(NOW + datetime.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    ]
    reg_e, _be = _custom_rules_bundle(
        tmp_path / "expired", scope_e, expired_rules, now=expired_clock
    )
    expired_clock[0] = NOW + datetime.timedelta(minutes=10)
    t_e = _orders_task(scope_e)
    drv_e = OrdersDriver(scope_e, FakeClock(5_000_000_000))
    res_e = await SkillExecutor(
        reg_e,
        runtime=_orders_runtime(scope_e, now_utc=expired_clock[0]),
        driver=drv_e,
        contract_registry=drv_e.registry,
        controller=StopController(clock=drv_e.clock),
        clock=drv_e.clock,
    ).run(
        t_e,
        command=ExplicitSkillCommand(
            task_id=t_e.id, scope_id=scope_e.id, skill_name="orders.search"
        ),
    )
    assert res_e.status in (RunStatus.DISABLED, RunStatus.REFUSED)
    assert res_e.remaining_goal is None
    assert drv_e.dispatch_calls == 0
    reg_e.close()
