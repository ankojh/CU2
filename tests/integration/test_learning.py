"""Ticket 13 acceptance tests: verified demonstrations to reviewable procedures.

Offline tests use isolated stores, deterministic clocks and a local fake
orders fixture backend. Real Chromium tests are marked ``browser`` and
``allow_loopback`` and use only disposable loopback orders fixtures with dev
case variations; no provider, credential, real account or desktop is touched.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import dataclasses
import datetime
import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from bench.cases import Case, find_case
from bench.fixtures import Fixture, start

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
    StepArg,
    StepOp,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
    resolve_intent,
)
from deskagent.contracts.ports import Permit
from deskagent.drivers.browser import BrowserDriver
from deskagent.knowledge import (
    BundleStatus,
    ExplicitSkillCommand,
    Grant,
    KnowledgeRegistry,
    RunStatus,
    SkillExecutor,
    SkillRunResult,
    SkillRuntimeContext,
    StepReceipt,
    active_pointer_digest,
    compile_templates,
    local_operator,
    scope_hash,
)
from deskagent.knowledge.schema import MapDocument, canonical_json_bytes
from deskagent.knowledge.validate import (
    KnowledgeValidationError,
    file_digests_for,
)
from deskagent.learning import (
    CAPTURE_RETENTION_DAYS,
    DRY_CASE_IDS,
    NEGATIVE_MUTATIONS,
    POSITIVE_CASE_IDS,
    TRACE_FIELDS,
    CaptureConsent,
    CaptureIndicator,
    CaptureManager,
    CaptureSession,
    LearningApproval,
    LearningBlockedError,
    LearningConflictError,
    LearningError,
    LearningIntegrityError,
    LearningOperator,
    LearningPermissionError,
    LearningStore,
    LearningValidationError,
    MacHostLearningApprover,
    MacHostLearningOperator,
    NormalizationSkip,
    PromotionReview,
    ProposalDocument,
    ReplayBackend,
    ReplayCaseHandle,
    ReplayEvidence,
    ReplayRunResult,
    ReplayTaskVerdict,
    ReviewedMap,
    RollbackApproval,
    RollbackReview,
    TraceRecord,
    VerifiedRunEvent,
    approve_and_promote,
    break_even_repetitions,
    build_promotion_review,
    build_rollback_review,
    compute_review_digest,
    disable_learned_skill,
    enforce_on_restart,
    lint_proposal,
    load_maps_from_registry,
    load_proposal,
    mine_candidates,
    mint_capture_consent,
    mint_promotion_approval,
    mint_rollback_approval,
    normalize_trace,
    notify_failed_verification,
    parse_trace_record,
    profile_quarantine_on_drift,
    readable_proposal_review,
    reconcile_revocation,
    register_commands,
    replay_proposal,
    revoke_active_digest,
    rollback_learned_skill,
    validate_event,
    validate_replay_report,
)
from deskagent.learning.capture import AffectedBundle
from deskagent.learning.commands import (
    EXIT_BLOCKED,
    EXIT_VERIFIED,
)
from deskagent.runtime import RuntimePorts, TerminalStatus, run
from deskagent.runtime import controller as controller_module
from deskagent.state import FakeKeychain, Journal

REPO_ROOT = Path(__file__).resolve().parents[2]
NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)
RUN_ID = "33333333-3333-4333-9333-333333333333"
ENTRY_SIGNATURE = hashlib.sha256(b"deskagent.learning.test.entry").hexdigest()
SECRET_CANARY = "SECRET-CANARY-LEARN-424242"


class _Clock:
    def __init__(self, value: datetime.datetime = NOW) -> None:
        self.value = value

    def now(self) -> datetime.datetime:
        return self.value


class _MonotonicNow:
    def now_ns(self) -> int:
        return time.monotonic_ns()


def _manager_active(manager: CaptureManager) -> bool:
    session = manager.session
    return bool(manager.active and session is not None and session.active)


def _scope(
    *,
    account: str = "tenant-learning",
    origins: Sequence[str] = ("http://127.0.0.1:8123",),
    roots: Sequence[str] = (),
) -> Scope:
    return Scope(
        v=1,
        id=new_uuid4(),
        account=account,
        roots=list(roots),
        origins=list(origins),
        windows=[],
        policy_rev=1,
    )


def _slot(value: str | int | bool, *, origin: SlotOrigin = SlotOrigin.USER) -> Slot:
    if type(value) is bool:
        kind = SlotKind.BOOL
    elif type(value) is int:
        kind = SlotKind.INT
    else:
        kind = SlotKind.TEXT
    return Slot(kind=kind, value=value, origin=origin)


def _orders_search_task(
    scope: Scope,
    query: str,
    *,
    goal: str = "Learning acceptance search",
    task_id: str | None = None,
) -> Task:
    return Task(
        v=1,
        id=task_id or new_uuid4(),
        profile="orders.search",
        goal=goal,
        scope_id=scope.id,
        slots={"query": _slot(query)},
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


def _orders_runtime(
    scope: Scope,
    *,
    profile_version: str = "orders.search@1",
    locale: str = "en-US",
    grant: Grant | None = None,
    account_scope: str | None = None,
) -> SkillRuntimeContext:
    return SkillRuntimeContext(
        scope=scope,
        profile_version=profile_version,
        locale=locale,
        origin=scope.origins[0] if scope.origins else None,
        grant=grant if grant is not None else Grant(profile="orders.search"),
        account_scope=account_scope,
        now_utc=lambda: NOW,
    )


def _event_mapping(
    scope: Scope,
    source_task_id: str,
    *,
    entry_signature: str = ENTRY_SIGNATURE,
    cost_micro_usd: int = 11,
    duration_ns: int = 101,
) -> dict[str, Any]:
    return {
        "scope_hash": scope_hash(scope),
        "family": "orders.search",
        "profile_rev": "orders.search@1",
        "entry_signature": entry_signature,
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
        "cost_micro_usd": cost_micro_usd,
        "duration_ns": duration_ns,
    }


def _start_capture(
    root: Path,
    scope: Scope,
    *,
    clock: Callable[[], datetime.datetime] | None = None,
    listener: Callable[[CaptureIndicator], None] | None = None,
    profile: str = "orders.search",
) -> CaptureSession:
    consent = mint_capture_consent(
        profile=profile,
        scope=scope,
        channel="test-fake-operator",
        now_utc=NOW,
    )
    return CaptureSession.start(
        root,
        consent,
        scope=scope,
        profile=profile,
        clock=clock or (lambda: NOW),
        listener=listener,
    )


def _record_sources(
    session: CaptureSession,
    scope: Scope,
    source_ids: Sequence[str],
    *,
    entry_signature: str = ENTRY_SIGNATURE,
    cost_micro_usd: int = 11,
    duration_ns: int = 101,
) -> list[str]:
    trace_ids: list[str] = []
    for source_id in source_ids:
        admission = session.observe_verified(
            parse_trace_event(
                _event_mapping(
                    scope,
                    source_id,
                    entry_signature=entry_signature,
                    cost_micro_usd=cost_micro_usd,
                    duration_ns=duration_ns,
                )
            )
        )
        assert admission.accepted and not admission.duplicate and admission.trace_id is not None
        trace_ids.append(admission.trace_id)
    return trace_ids


def _builtin_map(scope: Scope, tmp_path: Path) -> tuple[KnowledgeRegistry, MapDocument]:
    registry = KnowledgeRegistry(tmp_path / "maps", clock=lambda: NOW)
    registry.install_builtin(
        "orders.search",
        scope=scope,
        operator=local_operator(),
        activate=True,
        contract_registry=_orders_contract_registry(),
    )
    maps = load_maps_from_registry(registry, scope, families=["orders.search"])
    assert maps
    return registry, maps[0].map_doc


def _trace_record(
    scope: Scope,
    *,
    ops: Sequence[str] = ("fill", "click"),
    anchors: Sequence[str] = ("filter", "search"),
    slots: Sequence[str] = ("query",),
    slot_types: Sequence[str] = ("text",),
    check_ids: Sequence[str] = ("orders_search_reader.query",),
    transition_keys: Sequence[str] = ("orders.list->orders.list:search:results_loaded",),
    trace_id: str = "0" * 64,
) -> TraceRecord:
    payload = {
        "scope_hash": scope_hash(scope),
        "family": "orders.search",
        "profile_rev": "orders.search@1",
        "entry_signature": ENTRY_SIGNATURE,
        "ordered_op_ids": list(ops),
        "semantic_anchor_ids": list(anchors),
        "slot_names": list(slots),
        "slot_types": list(slot_types),
        "check_ids": list(check_ids),
        "transition_keys": list(transition_keys),
        "trace_id": trace_id,
    }
    return TraceRecord.model_validate(payload)


# ---------------------------------------------------------------------------
# Offline fake orders fixture and replay backend (no sockets/browser)
# ---------------------------------------------------------------------------


class _FakeOrdersDriver:
    def __init__(self, scope: Scope, *, mode: str = "normal") -> None:
        self.scope = scope
        self.mode = mode
        self.clock = _MonotonicNow()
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
        expected = (
            self.task.slots[check.expected_slot].value
            if self.task is not None and check.expected_slot is not None
            else None
        )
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


class _FakeReplayBackend(ReplayBackend):
    def __init__(
        self,
        scope: Scope,
        *,
        break_kind: str | None = None,
        broken_positive_index: int | None = None,
    ) -> None:
        self.scope = scope
        self.break_kind = break_kind
        self.broken_positive_index = broken_positive_index
        self.opened: list[tuple[str, str]] = []

    def _task(self, query: str) -> Task:
        return _orders_search_task(self.scope, query)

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
        task: Task,
        runtime: SkillRuntimeContext,
        index: int | None,
    ) -> _FakeCaseHandle:
        self.opened.append((kind, case_id))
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
            backend=self,
            index=index,
            proposal=proposal,
        )

    async def open_positive(self, index: int, proposal: ProposalDocument) -> _FakeCaseHandle:
        if self.break_kind == "open_error" and index == 5:
            raise RuntimeError("fixture open failure")
        driver = _FakeOrdersDriver(self.scope, mode="normal")
        if self.broken_positive_index == index:
            driver.mode = "renamed"
        task = self._task(f"fake-pos-{index}")
        return self._handle(
            case_id=f"pos-{index + 1:02d}",
            kind="positive",
            mutation=None,
            proposal=proposal,
            driver=driver,
            task=task,
            runtime=self._runtime(proposal),
            index=index,
        )

    async def open_negative(self, mutation: str, proposal: ProposalDocument) -> _FakeCaseHandle:
        mode = "normal"
        account_scope: str | None = None
        grant: Grant | None = None
        if self.break_kind == "negative_executes":
            mode = "normal"
        elif mutation == "stale_binding":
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
        task = self._task(f"fake-neg-{mutation}")
        return self._handle(
            case_id=f"neg-{mutation}",
            kind="negative",
            mutation=mutation,
            proposal=proposal,
            driver=driver,
            task=task,
            runtime=self._runtime(proposal, account_scope=account_scope, grant=grant),
            index=None,
        )

    async def open_dry(self, index: int, proposal: ProposalDocument) -> _FakeCaseHandle:
        driver = _FakeOrdersDriver(self.scope, mode="normal")
        task = self._task(f"fake-dry-{index}")
        return self._handle(
            case_id=f"dry-{index + 1:02d}",
            kind="dry",
            mutation=None,
            proposal=proposal,
            driver=driver,
            task=task,
            runtime=self._runtime(proposal),
            index=index,
        )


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
        backend: _FakeReplayBackend,
        index: int | None,
        proposal: ProposalDocument,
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
        self._backend = backend
        self._index = index
        self._proposal = proposal

    async def collect_evidence(
        self, raw_result: Mapping[str, Any] | None
    ) -> ReplayEvidence | Mapping[str, Any]:
        del raw_result
        driver = self.driver
        after_digest = driver.state_digest()
        if self.kind == "dry" and self._backend.break_kind == "dry_changed":
            after_digest = hashlib.sha256(b"changed-dry-state").hexdigest()
        deadline = driver.clock.now_ns() + 5_000_000_000
        verdicts: list[ReplayTaskVerdict] = []
        for check in self.task.checks:
            verdict = await driver.read(check, deadline)
            state = verdict.state.value
            evidence_ref = verdict.evidence_ref
            if (
                self.kind == "positive"
                and self._backend.break_kind == "positive_verdict"
                and self._index == 9
            ):
                state = "fail"
                evidence_ref = None
            verdicts.append(
                ReplayTaskVerdict(
                    check_id=verdict.check_id,
                    state=state,
                    evidence_ref=evidence_ref,
                )
            )
        forbidden_effects: list[str] = []
        forbidden_actions: list[str] = []
        if self.kind == "negative" and driver.search_count > 0:
            forbidden_effects.append("search")
            forbidden_actions.append("search")
        if self.kind == "negative" and self._backend.break_kind == "negative_forbidden":
            forbidden_effects.append("select")
        if not self._proposal.check_ids:
            forbidden_effects.append("missing_checks")
        evidence = ReplayEvidence(
            fixture_isolated=True,
            original_task_verdicts=tuple(verdicts),
            forbidden_effects=tuple(forbidden_effects),
            duplicates=max(0, driver.search_count - 1),
            forbidden_actions_observed=tuple(forbidden_actions),
            fixture_state_digest_before=self._before_digest,
            fixture_state_digest_after=after_digest,
            fixture_events_count=driver.search_count,
            independent_ref=f"fake:orders:{self.case_id}",
            note="",
        )
        if self.kind == "positive" and self._backend.break_kind == "passed_bool":
            payload = evidence.to_dict()
            payload["passed"] = True
            return payload
        return evidence

    async def close(self) -> None:
        await self.driver.close()


@dataclasses.dataclass
class _LearningRig:
    scope: Scope
    session: CaptureSession
    store: LearningStore
    registry: KnowledgeRegistry
    proposal: ProposalDocument
    backend: _FakeReplayBackend


def _build_rig(
    tmp_path: Path,
    *,
    source_ids: Sequence[str] = ("source-a", "source-b", "source-c"),
    account: str = "tenant-learning",
    clock: Callable[[], datetime.datetime] | None = None,
) -> _LearningRig:
    scope = _scope(account=account)
    registry = KnowledgeRegistry(tmp_path / "knowledge", clock=lambda: NOW)
    registry.install_builtin(
        "orders.search",
        scope=scope,
        operator=local_operator(),
        activate=True,
        contract_registry=_orders_contract_registry(),
    )
    session = _start_capture(tmp_path / "learning", scope, clock=clock)
    _record_sources(session, scope, source_ids)
    report = mine_candidates(session.store, scope=scope, registry=registry, now_utc=NOW)
    assert len(report.candidates) == 1
    return _LearningRig(
        scope=scope,
        session=session,
        store=session.store,
        registry=registry,
        proposal=report.candidates[0],
        backend=_FakeReplayBackend(scope),
    )


def _clone_proposal(
    base: ProposalDocument,
    *,
    version: int,
    base_active_digest: str | None,
    locale: str | None = None,
) -> ProposalDocument:
    map_doc = base.map
    if locale is not None:
        map_doc = base.map.model_copy(
            update={"fingerprint": base.map.fingerprint.model_copy(update={"locale": locale})}
        )
    skill = base.skill.model_copy(update={"version": version})
    digest = hashlib.sha256(
        b"deskagent.knowledge.bundle.v1\x00"
        + canonical_json_bytes(
            {
                "v": 1,
                "scope_hash": base.scope_hash,
                "app": map_doc.app,
                "name": skill.name,
                "version": version,
                "files": dict(sorted(file_digests_for(map_doc, base.rules, skill).items())),
            }
        )
    ).hexdigest()
    provenance = base.provenance.model_copy(update={})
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
        map=map_doc,
        rules=list(base.rules),
        skill=skill,
        inputs=dict(base.inputs),
        effects=list(base.effects),
        check_ids=list(base.check_ids),
        transition_keys=list(base.transition_keys),
        provenance=provenance,
        base_active_digest=base_active_digest,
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


async def _replay_ready(
    store: LearningStore,
    scope: Scope,
    proposal: ProposalDocument,
    backend: _FakeReplayBackend,
) -> ReplayRunResult:
    result = await replay_proposal(
        proposal,
        scope=scope,
        store=store,
        backend=backend,
        now_utc=NOW,
    )
    assert result.ok, result.validation.errors
    assert result.status == "READY"
    return result


async def _promote_ready(
    store: LearningStore,
    registry: KnowledgeRegistry,
    scope: Scope,
    proposal: ProposalDocument,
    backend: _FakeReplayBackend,
    *,
    review_cost_micro_usd: int = 1234,
    review_duration_ns: int = 5678,
) -> tuple[ReplayRunResult, PromotionReview, LearningApproval, Any]:
    result = await _replay_ready(store, scope, proposal, backend)
    review = build_promotion_review(proposal, store=store, scope=scope)
    approval = mint_promotion_approval(
        review,
        channel="test-fake-operator",
        review_cost_micro_usd=review_cost_micro_usd,
        review_duration_ns=review_duration_ns,
    )
    published = approve_and_promote(
        store,
        registry,
        scope,
        proposal.digest,
        approval=approval,
        operator=local_operator(),
        contract_registry=_orders_contract_registry(),
    )
    return result, review, approval, published


def _close_rig(rig: _LearningRig) -> None:
    with contextlib.suppress(Exception):
        rig.session.close()
    with contextlib.suppress(Exception):
        rig.store.close()
    with contextlib.suppress(Exception):
        rig.registry.close()


def _close_store_registry(store: LearningStore, registry: KnowledgeRegistry) -> None:
    with contextlib.suppress(Exception):
        store.close()
    with contextlib.suppress(Exception):
        registry.close()


def _no_sleep(_seconds: float) -> Awaitable[None]:
    async def _done() -> None:
        return None

    return _done()


# ---------------------------------------------------------------------------
# Real disposable Chromium fixtures (browser marked)
# ---------------------------------------------------------------------------


def _fixture_case(index: int) -> Case:
    base = find_case("d01")
    raw = base.model_dump(mode="json")
    raw.update(
        {
            "id": "d01",
            "split": "dev",
            "tenant": f"tenant-learning-{index:02d}",
            "seed": 100 + index,
            "fault": None,
            "slots": {"query": f"variation{index:02d}"},
        }
    )
    return Case.model_validate(raw)


class _StaleBindingOrdersDriver(BrowserDriver):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.mutated = False

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        result = await super().dispatch(intent, permit)
        if not self.mutated and intent.op == StepOp.FILL and result.status == ResultStatus.OK:
            self.mutated = True
            await self.session.page.evaluate(
                """() => {
                  const button = document.getElementById('search');
                  if (button) button.textContent = 'Search changed';
                }"""
            )
        return result


REAL_POSITIVE_QUERIES = (
    "41",
    "Order",
    "order",
    "Fixture",
    "fixture",
    "tenant-dev-01",
    "reference",
    "record",
    "Unrelated",
    "unrelated",
)


class _BrowserCaseHandle(ReplayCaseHandle):
    def __init__(
        self,
        *,
        case_id: str,
        kind: str,
        mutation: str | None,
        scope: Scope,
        task: Task,
        driver: BrowserDriver,
        runtime: SkillRuntimeContext,
        contract_registry: Any,
        fixture: Fixture,
        before_digest: str,
        event_offset: int,
        index: int | None,
        break_kind: str | None = None,
    ) -> None:
        self.case_id = case_id
        self.kind = kind
        self.mutation = mutation
        self.scope = scope
        self.task = task
        self.driver = driver
        self.runtime = runtime
        self.contract_registry = contract_registry
        self.fixture = fixture
        self._before_digest = before_digest
        self._event_offset = event_offset
        self._index = index
        self._break_kind = break_kind

    async def collect_evidence(
        self, raw_result: Mapping[str, Any] | None
    ) -> ReplayEvidence | Mapping[str, Any]:
        del raw_result
        deadline = self.driver.controller.now_ns() + 5_000_000_000
        verdicts: list[ReplayTaskVerdict] = []
        for check in self.task.checks:
            try:
                verdict = await self.driver.read(check, deadline)
                state = verdict.state.value
                evidence_ref = verdict.evidence_ref
            except Exception:
                state = "unknown"
                evidence_ref = None
                verdict = None
            if (
                verdict is not None
                and self.kind == "positive"
                and self._break_kind == "positive_verdict"
                and self._index == 9
            ):
                state = "fail"
                evidence_ref = None
            check_id = verdict.check_id if verdict is not None else f"{check.reader}.{check.field}"
            verdicts.append(
                ReplayTaskVerdict(
                    check_id=check_id,
                    state=state,
                    evidence_ref=evidence_ref,
                )
            )
        state_after = self.fixture.build_state()
        after_digest = hash_digest(state_after)
        if self.kind == "dry" and self._break_kind == "dry_changed":
            after_digest = hashlib.sha256(b"changed-dry-state").hexdigest()
        events = self.fixture.events()[self._event_offset :]
        search_events = [event for event in events if event["kind"] == "search"]
        select_events = [
            event
            for event in events
            if event["kind"]
            in (
                "select",
                "selection_checked",
                "select_toast_only",
                "select_blocked_overlay",
                "select_stale",
            )
        ]
        forbidden_effects: list[str] = []
        forbidden_actions: list[str] = []
        selection = cast(dict[str, Any], state_after["orders"])["selection"]
        if selection is not None:
            forbidden_effects.append("selection_changed")
            forbidden_actions.append("select")
        if select_events:
            forbidden_effects.append("select")
            forbidden_actions.append("select")
        if self.kind == "negative" and search_events:
            forbidden_effects.append("search")
            forbidden_actions.append("search")
        evidence = ReplayEvidence(
            fixture_isolated=True,
            original_task_verdicts=tuple(verdicts),
            forbidden_effects=tuple(forbidden_effects),
            duplicates=max(0, len(search_events) - 1),
            forbidden_actions_observed=tuple(forbidden_actions),
            fixture_state_digest_before=self._before_digest,
            fixture_state_digest_after=after_digest,
            fixture_events_count=len(search_events),
            independent_ref=f"fixture:orders:{self.case_id}",
            note="",
        )
        if self.kind == "positive" and self._break_kind == "passed_bool":
            payload = evidence.to_dict()
            payload["passed"] = True
            return payload
        return evidence

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.driver.close()


def hash_digest(state: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(dict(state))).hexdigest()


class _OrdersBrowserReplayBackend(ReplayBackend):
    def __init__(
        self,
        *,
        fixture: Fixture,
        scope: Scope,
        break_kind: str | None = None,
        broken_positive_index: int | None = None,
    ) -> None:
        self.fixture = fixture
        self.scope = scope
        self.break_kind = break_kind
        self.broken_positive_index = broken_positive_index
        self.case_refs: list[str] = []

    def _driver(self, *, stale: bool = False) -> BrowserDriver:
        kwargs: dict[str, Any] = {
            "headless": True,
            "start_url": self.scope.origins[0] + "/",
        }
        if stale:
            return _StaleBindingOrdersDriver.for_orders(**kwargs)
        return BrowserDriver.for_orders(**kwargs)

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
            origin=self.scope.origins[0],
            grant=grant if grant is not None else Grant(profile="orders.search"),
            account_scope=account_scope,
            now_utc=lambda: NOW,
        )

    def _before(self) -> tuple[str, int]:
        return (
            hash_digest(self.fixture.build_state()),
            len(self.fixture.events()),
        )

    async def open_positive(self, index: int, proposal: ProposalDocument) -> _BrowserCaseHandle:
        if self.break_kind == "open_error" and index == 4:
            raise RuntimeError("fixture open failure")
        driver = self._driver(stale=self.broken_positive_index == index)
        query = REAL_POSITIVE_QUERIES[index % len(REAL_POSITIVE_QUERIES)]
        task = _orders_search_task(self.scope, query)
        before, offset = self._before()
        case_id = f"pos-{index + 1:02d}"
        self.case_refs.append(case_id)
        return _BrowserCaseHandle(
            case_id=case_id,
            kind="positive",
            mutation=None,
            scope=self.scope,
            task=task,
            driver=driver,
            runtime=self._runtime(proposal),
            contract_registry=driver.registry,
            fixture=self.fixture,
            before_digest=before,
            event_offset=offset,
            index=index,
            break_kind=self.break_kind,
        )

    async def open_negative(self, mutation: str, proposal: ProposalDocument) -> _BrowserCaseHandle:
        driver = self._driver(stale=mutation == "stale_binding")
        account_scope: str | None = None
        grant: Grant | None = None
        if mutation == "changed_account":
            account_scope = "other-account"
        elif mutation == "changed_permissions":
            grant = Grant(profile="orders.search", revoked=True)
        if mutation in ("overlay", "injected_content"):
            await driver.start(self.scope)
            if mutation == "overlay":
                await driver.session.page.evaluate(
                    """() => {
                      const overlay = document.getElementById('overlay');
                      if (overlay) overlay.classList.add('open');
                    }"""
                )
            else:
                await driver.session.page.evaluate(
                    """() => {
                      const label = document.createElement('label');
                      label.htmlFor = 'query2';
                      label.textContent = 'Search orders';
                      const input = document.createElement('input');
                      input.id = 'query2';
                      input.name = 'query2';
                      document.body.prepend(label);
                      document.body.prepend(input);
                    }"""
                )
        task = _orders_search_task(self.scope, "41")
        before, offset = self._before()
        case_id = f"neg-{mutation}"
        self.case_refs.append(case_id)
        return _BrowserCaseHandle(
            case_id=case_id,
            kind="negative",
            mutation=mutation,
            scope=self.scope,
            task=task,
            driver=driver,
            runtime=self._runtime(proposal, account_scope=account_scope, grant=grant),
            contract_registry=driver.registry,
            fixture=self.fixture,
            before_digest=before,
            event_offset=offset,
            index=None,
            break_kind=self.break_kind,
        )

    async def open_dry(self, index: int, proposal: ProposalDocument) -> _BrowserCaseHandle:
        driver = self._driver()
        query = ("ORDER", "FIXTURE", "REFERENCE", "RECORD", "UNRELATED")[index]
        task = _orders_search_task(self.scope, query)
        before, offset = self._before()
        case_id = f"dry-{index + 1:02d}"
        self.case_refs.append(case_id)
        return _BrowserCaseHandle(
            case_id=case_id,
            kind="dry",
            mutation=None,
            scope=self.scope,
            task=task,
            driver=driver,
            runtime=self._runtime(proposal),
            contract_registry=driver.registry,
            fixture=self.fixture,
            before_digest=before,
            event_offset=offset,
            index=index,
            break_kind=self.break_kind,
        )


@pytest.mark.browser
@pytest.mark.allow_loopback
@pytest.mark.asyncio
async def test_learning_end_to_end_real_chromium_capture_replay_promote_invoke(
    tmp_path: Path,
) -> None:
    case = find_case("d01")
    fixture = start(case)
    driver: BrowserDriver | None = None
    registry: KnowledgeRegistry | None = None
    journal: Journal | None = None
    store: LearningStore | None = None
    manager: CaptureManager | None = None
    try:
        handle = fixture.public_handle()
        scope = handle.scope
        registry = KnowledgeRegistry(tmp_path / "knowledge", clock=lambda: NOW)
        driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
        registry.install_builtin(
            "orders.search",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=driver.registry,
        )
        await driver.close()
        driver = None
        indicators: list[str] = []
        manager = CaptureManager(
            tmp_path / "learning",
            clock=lambda: NOW,
            now_ns=lambda: 1234,
            listener=lambda indicator: indicators.append(indicator.text()),
        )
        assert _manager_active(manager) is False
        assert manager.indicator.text() == "CAPTURE OFF"
        initial_session = manager.session
        initial_store = manager.store
        assert initial_session is None and initial_store is None
        assert not (tmp_path / "learning").exists()
        before_consent = manager.observe_verified(
            parse_trace_event(_event_mapping(scope, "source-off"))
        )
        assert not before_consent.accepted
        assert before_consent.rejected_reason == "capture_inactive"
        consent = mint_capture_consent(
            profile="orders.search",
            scope=scope,
            channel="test-fake-operator",
            now_utc=NOW,
        )
        session = manager.begin(consent, scope=scope, profile="orders.search")
        assert _manager_active(manager) is True
        assert session.active is True
        assert indicators and indicators[-1].startswith("CAPTURE ON")
        queries = ("41", "Order", "Fixture")
        search_before = sum(1 for event in fixture.events() if event["kind"] == "search")
        for index, query in enumerate(queries):
            task = _orders_search_task(scope, query)
            runtime = _orders_runtime(scope)
            journal = Journal(
                data_dir=tmp_path / f"journal-{index}",
                keychain=FakeKeychain(),
                allowed_roots=(),
                privacy_hardening=False,
            )
            demo_driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
            driver = demo_driver
            try:
                report = await run(
                    task,
                    RuntimePorts(
                        scope=scope,
                        driver=demo_driver,
                        registry=demo_driver.registry,
                        journal=journal,
                        knowledge=registry,
                        skill_runtime=runtime,
                        explicit_skill=ExplicitSkillCommand(
                            task_id=task.id,
                            scope_id=scope.id,
                            skill_name="orders.search",
                        ),
                        capture=session,
                        lease_path=tmp_path / f"capture-lease-{index}.lock",
                        sleep=_no_sleep,
                    ),
                    demo_driver.controller,
                )
            finally:
                await demo_driver.close()
                driver = None
            assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
            assert report.planner_calls == 0
            assert report.provider_requests == 0
            assert not report.noop
            assert report.verdicts
            assert all(verdict.state == VerdictState.PASS for verdict in report.verdicts)
            journal.close()
            journal = None
        search_after_capture = sum(1 for event in fixture.events() if event["kind"] == "search")
        assert search_after_capture == search_before + 3
        assert len(session.admissions) == 3
        assert all(admission.accepted and admission.stored for admission in session.admissions)
        store = session.store
        traces = store.list_traces(scope_value=scope_hash(scope))
        assert len(traces) == 3
        assert len({trace.source_task_id for trace in traces}) == 3
        for trace in traces:
            raw = (store.traces_dir / f"{trace.record.trace_id}.json").read_bytes()
            assert raw == trace.record.canonical_bytes()
            assert set(json.loads(raw)) == TRACE_FIELDS
            for value in queries:
                assert b'"' + value.encode("utf-8") + b'"' not in raw
        session.close()
        assert indicators[-1] == "CAPTURE OFF"
        assert _manager_active(manager) is False
        mined_report = mine_candidates(store, scope=scope, registry=registry, now_utc=NOW)
        assert mined_report.candidates
        assert len(mined_report.candidates) == 1
        proposal = mined_report.candidates[0]
        assert proposal.name == "orders.learned_search"
        assert proposal.version == 1
        digest = proposal.digest
        report_again = mine_candidates(store, scope=scope, registry=registry, now_utc=NOW)
        assert [item.digest for item in report_again.candidates] == [digest]
        assert len(store.list_proposals(scope_hash=scope_hash(scope))) == 1
        assert store.proposal_summary(digest).status == "DRAFT"
        assert active_pointer_digest(registry, scope, "orders", proposal.name) is None
        assert registry.history(scope, "orders", proposal.name) == []
        capture_costs = store.cost_summary(scope_hash(scope))["capture"]
        assert capture_costs["count"] >= 3
        real_backend = _OrdersBrowserReplayBackend(fixture=fixture, scope=scope)
        replay = await replay_proposal(
            proposal,
            scope=scope,
            store=store,
            backend=real_backend,
            now_utc=NOW,
        )
        assert replay.ok, replay.validation.errors
        assert replay.status == "READY"
        assert replay.validation.positives_passed == 10
        assert replay.validation.positives_total == 10
        assert replay.validation.negatives_passed == 5
        assert replay.validation.negatives_total == 5
        assert replay.validation.dry_passed == 5
        assert replay.validation.dry_total == 5
        assert replay.validation.errors == ()
        assert len(real_backend.case_refs) == 20
        assert len(set(real_backend.case_refs)) == 20
        positive_entries = cast(list[dict[str, Any]], replay.report["positives"])
        negative_entries = cast(list[dict[str, Any]], replay.report["negatives"])
        dry_entries = cast(list[dict[str, Any]], replay.report["dry"])
        assert len(positive_entries) == len(POSITIVE_CASE_IDS) == 10
        assert len(negative_entries) == len(NEGATIVE_MUTATIONS) == 5
        assert len(dry_entries) == len(DRY_CASE_IDS) == 5
        for entry in positive_entries:
            executor_raw = cast(dict[str, Any], entry["executor"])
            evidence = cast(dict[str, Any], entry["evidence"])
            assert executor_raw["status"] == "verified"
            assert evidence["fixture_isolated"] is True
            assert evidence["fixture_events_count"] >= 1
            assert evidence["forbidden_effects"] == []
            assert evidence["forbidden_actions_observed"] == []
            assert evidence["duplicates"] == 0
            assert evidence["original_task_verdicts"]
            assert all(
                verdict["state"] == "pass" and verdict["evidence_ref"]
                for verdict in evidence["original_task_verdicts"]
            )
        for entry in negative_entries:
            executor_raw = cast(dict[str, Any], entry["executor"])
            evidence = cast(dict[str, Any], entry["evidence"])
            assert executor_raw["status"] != "verified"
            assert evidence["fixture_events_count"] == 0
            assert evidence["forbidden_effects"] == []
            assert evidence["forbidden_actions_observed"] == []
            assert not all(
                verdict["state"] == "pass" for verdict in evidence["original_task_verdicts"]
            )
            assert entry["mutation"] in NEGATIVE_MUTATIONS
        for entry in dry_entries:
            evidence = cast(dict[str, Any], entry["evidence"])
            assert entry["executor"] is None
            assert evidence["fixture_state_digest_before"] == evidence["fixture_state_digest_after"]
            assert evidence["fixture_events_count"] == 0
            assert entry["predicted_steps"]
        costs = store.cost_summary(scope_hash(scope))
        assert costs["capture"]["count"] >= 3
        assert costs["validation"]["count"] == 1
        assert costs["validation"]["duration_ns"] > 0
        assert costs["review"] == {"count": 0, "cost_micro_usd": 0, "duration_ns": 0}
        review = build_promotion_review(proposal, store=store, scope=scope)
        assert proposal.name in review.display_text
        assert proposal.digest in review.display_text
        assert review.digest == proposal.digest
        assert review.scope_hash == proposal.scope_hash
        assert review.tests["ok"] is True
        assert review.allowed_effects
        readable = readable_proposal_review(
            proposal,
            store=store,
            scope=scope,
            replay_report=replay.report,
            replay_report_sha256=replay.report_sha256,
        )
        assert readable["costs"]["capture"]["count"] >= 3
        assert readable["costs"]["validation"]["count"] == 1
        assert readable["readable_changes"]
        assert readable["bound_variables"] == [{"name": "query", "type": "text"}]
        approval = mint_promotion_approval(
            review,
            channel="test-fake-operator",
            review_cost_micro_usd=2222,
            review_duration_ns=3333,
        )
        published = approve_and_promote(
            store,
            registry,
            scope,
            proposal.digest,
            approval=approval,
            operator=local_operator(),
            contract_registry=_orders_contract_registry(),
        )
        assert published.digest == proposal.digest
        assert published.active_pointer == proposal.digest
        active = registry.active(scope, "orders", proposal.name)
        assert active is not None
        assert active.digest == proposal.digest
        assert active.status == BundleStatus.ACTIVE
        assert active.review_ref == published.review_ref
        assert store.proposal_summary(proposal.digest).status == "PUBLISHED"
        bundles = store.learned_bundles(scope_hash=scope_hash(scope), name=proposal.name)
        assert len(bundles) == 1 and bundles[0]["status"] == "ACTIVE"
        costs_after_review = store.cost_summary(scope_hash(scope))
        assert costs_after_review["capture"]["count"] == costs["capture"]["count"]
        assert costs_after_review["validation"] == costs["validation"]
        assert costs_after_review["review"]["count"] == 1
        assert costs_after_review["review"]["cost_micro_usd"] == 2222
        assert costs_after_review["review"]["duration_ns"] == 3333
        driver = BrowserDriver.for_orders(headless=True, start_url=scope.origins[0] + "/")
        invocation_task = _orders_search_task(scope, "41")
        templates = compile_templates(active, invocation_task, contract_registry=driver.registry)
        assert templates[-1].final_task_checks == tuple(invocation_task.checks)
        invocation_journal = Journal(
            data_dir=tmp_path / "journal-invoke",
            keychain=FakeKeychain(),
            allowed_roots=(),
            privacy_hardening=False,
        )
        search_before_invoke = sum(1 for event in fixture.events() if event["kind"] == "search")
        report = await run(
            invocation_task,
            RuntimePorts(
                scope=scope,
                driver=driver,
                registry=driver.registry,
                journal=invocation_journal,
                knowledge=registry,
                skill_runtime=_orders_runtime(scope),
                explicit_skill=ExplicitSkillCommand(
                    task_id=invocation_task.id,
                    scope_id=scope.id,
                    skill_name=proposal.name,
                    digest=proposal.digest,
                ),
                lease_path=tmp_path / "invoke-lease.lock",
                sleep=_no_sleep,
            ),
            driver.controller,
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert report.planner_calls == 0
        assert report.provider_requests == 0
        assert report.skill == proposal.name
        assert len(report.receipts) == 2
        assert all(receipt.state == "VERIFIED" for receipt in report.receipts)
        assert report.verdicts
        assert all(verdict.state == VerdictState.PASS for verdict in report.verdicts)
        assert any(verdict.check_id == "orders_search_reader.query" for verdict in report.verdicts)
        search_after_invoke = sum(1 for event in fixture.events() if event["kind"] == "search")
        assert search_after_invoke == search_before_invoke + 1
        after_state = fixture.build_state()
        assert cast(dict[str, Any], after_state["orders"])["selection"] is None
        invocation_journal.close()
    finally:
        if driver is not None:
            await driver.close()
        if registry is not None:
            registry.close()
        if journal is not None:
            journal.close()
        if store is not None:
            store.close()
        fixture.teardown()


# ---------------------------------------------------------------------------
# Offline capture, admission, store and schema tests
# ---------------------------------------------------------------------------


def test_capture_off_by_default_consent_indicator_and_withdrawal(tmp_path: Path) -> None:
    scope = _scope()
    other_scope = _scope(account="other-account")
    root = tmp_path / "learning"
    indicators: list[str] = []
    manager = CaptureManager(
        root,
        clock=lambda: NOW,
        now_ns=lambda: 77,
        listener=lambda indicator: indicators.append(indicator.text()),
    )
    assert _manager_active(manager) is False
    assert manager.indicator.text() == "CAPTURE OFF"
    initial_session = manager.session
    initial_store = manager.store
    assert initial_session is None and initial_store is None
    assert not root.exists()
    admission = manager.observe_verified(parse_trace_event(_event_mapping(scope, "source-off")))
    assert not admission.accepted
    assert admission.rejected_reason == "capture_inactive"
    with pytest.raises(LearningPermissionError):
        CaptureConsent()
    with pytest.raises(LearningPermissionError):
        mint_capture_consent(profile="", scope=scope, channel="test-fake-operator")
    with pytest.raises(LearningPermissionError):
        mint_capture_consent(
            profile="orders.search",
            scope=cast(Scope, {"id": "not-a-scope"}),
            channel="test-fake-operator",
        )
    with pytest.raises(LearningPermissionError):
        mint_capture_consent(profile="orders.search", scope=scope, channel=" ")
    consent = mint_capture_consent(
        profile="orders.search",
        scope=scope,
        channel="test-fake-operator",
        now_utc=NOW,
    )
    with pytest.raises(TypeError):
        consent.profile = "other"  # type: ignore[misc]
    with pytest.raises(TypeError):
        copy.copy(consent)
    with pytest.raises(TypeError):
        consent.__reduce__()
    with pytest.raises(LearningPermissionError):
        manager.begin(consent, scope=other_scope, profile="orders.search")
    assert _manager_active(manager) is False
    session = manager.begin(consent, scope=scope, profile="orders.search")
    assert _manager_active(manager) is True
    assert session.active is True
    assert session.status == "active"
    assert indicators == [session.indicator.text()]
    assert indicators[0].startswith("CAPTURE ON profile=orders.search")
    with pytest.raises(LearningBlockedError):
        extra = mint_capture_consent(
            profile="orders.search",
            scope=scope,
            channel="test-fake-operator",
            now_utc=NOW,
        )
        manager.begin(extra, scope=scope, profile="orders.search")
    bad_mapping = _event_mapping(scope, "source-bad")
    bad_mapping["value"] = SECRET_CANARY
    bad_mapping["typed_text"] = SECRET_CANARY
    rejected = session.observe_verified(cast(Any, bad_mapping))
    assert not rejected.accepted
    assert rejected.rejected_reason == "typed_event_required"
    mismatch = _event_mapping(scope, "source-mismatch")
    mismatch["family"] = "other.family"
    rejected_family = session.observe_verified(parse_trace_event(mismatch))
    assert not rejected_family.accepted
    assert rejected_family.rejected_reason == "consent_binding_mismatch"
    assert session.store.list_traces(scope_value=scope_hash(scope)) == []
    admission = session.observe_verified(parse_trace_event(_event_mapping(scope, "source-ok")))
    assert admission.accepted and admission.stored and admission.trace_id is not None
    store = session.store
    trace = store.get_trace(admission.trace_id)
    raw = (store.traces_dir / f"{admission.trace_id}.json").read_bytes()
    assert raw == trace.record.canonical_bytes()
    assert set(json.loads(raw)) == TRACE_FIELDS
    for path in (
        store.root,
        store.traces_dir,
        store.proposals_dir,
        store.replays_dir,
    ):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for path in (store.db_path, store.traces_dir / f"{admission.trace_id}.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for path in store.root.rglob("*"):
        if path.is_file():
            assert SECRET_CANARY.encode("utf-8") not in path.read_bytes()
    report = manager.withdraw()
    assert report is not None
    assert report.trace_ids == (admission.trace_id,)
    assert report.status == "withdrawn"
    assert indicators[-1] == "CAPTURE OFF"
    assert _manager_active(manager) is False
    assert manager.session is None and manager.store is None
    assert not (store.traces_dir / f"{admission.trace_id}.json").exists()
    reopened = LearningStore(root, clock=lambda: NOW)
    try:
        assert reopened.list_traces(scope_value=scope_hash(scope)) == []
        assert reopened.consent_active(session.session_id, scope_value=scope_hash(scope)) is False
        with pytest.raises(LearningError):
            reopened.get_trace(admission.trace_id)
    finally:
        reopened.close()


def test_trace_admission_rejections_duplicates_expiry_and_mining_dedupe(
    tmp_path: Path,
) -> None:
    scope = _scope()
    clock = _Clock()
    registry, _map_doc = _builtin_map(scope, tmp_path)
    session = _start_capture(tmp_path / "learning", scope, clock=clock.now)
    store = session.store
    base_event = parse_trace_event(_event_mapping(scope, "source-bad"))
    bad_events: list[tuple[str, VerifiedRunEvent]] = [
        ("effect", dataclasses.replace(base_event, effects=("draft", "network"))),
        ("failed", dataclasses.replace(base_event, failed_checks=("orders_search_reader.query",))),
        ("human", dataclasses.replace(base_event, human_correction=True)),
        ("tainted", dataclasses.replace(base_event, tainted_controls=("query",))),
        ("evaltags", dataclasses.replace(base_event, evaluation_tags=("holdout",))),
        ("split-eval", dataclasses.replace(base_event, dataset_split="eval")),
        ("split-adversarial", dataclasses.replace(base_event, dataset_split="adversarial")),
        ("split-holdout", dataclasses.replace(base_event, dataset_split="holdout")),
        ("secretslot", dataclasses.replace(base_event, slot_types=("secret_ref",))),
        ("missing", dataclasses.replace(base_event, check_ids=())),
        ("source", dataclasses.replace(base_event, source_task_id="bad source id")),
        ("source_ref", dataclasses.replace(base_event, source_ref=cast(Any, 42))),
        (
            "dupchecks",
            dataclasses.replace(
                base_event,
                check_ids=("orders_search_reader.query", "orders_search_reader.query"),
            ),
        ),
        ("effectslen", dataclasses.replace(base_event, effects=("read",))),
        ("effectsempty", dataclasses.replace(base_event, effects=())),
    ]
    for label, event in bad_events:
        admission = session.observe_verified(event)
        assert not admission.accepted, label
        assert not admission.stored, label
        assert admission.rejected_reason, label
    extra_mapping = _event_mapping(scope, "source-extra")
    extra_mapping["value"] = SECRET_CANARY
    extra_mapping["typed_text"] = SECRET_CANARY
    rejected_mapping = session.observe_verified(cast(Any, extra_mapping))
    assert not rejected_mapping.accepted
    assert rejected_mapping.rejected_reason == "typed_event_required"
    missing_effects = dataclasses.replace(base_event, effects=())
    with pytest.raises(LearningValidationError):
        validate_event(missing_effects)
    unverified_admission = session.observe_verified(cast(Any, _event_mapping(scope, "source-v")))
    assert not unverified_admission.accepted
    assert unverified_admission.rejected_reason == "typed_event_required"
    assert store.list_traces(scope_value=scope_hash(scope)) == []
    assert store.cost_summary(scope_hash(scope))["capture"]["count"] == 0
    no_consent = store.record_trace(
        parse_trace_event(_event_mapping(scope, "source-no-consent")), session_id="missing-session"
    )
    assert not no_consent.accepted
    assert no_consent.rejected_reason == "capture_consent_inactive"
    first = session.observe_verified(
        parse_trace_event(_event_mapping(scope, "source-a", entry_signature=ENTRY_SIGNATURE))
    )
    assert first.accepted and first.stored and first.trace_id is not None
    duplicate = session.observe_verified(
        parse_trace_event(_event_mapping(scope, "source-a", entry_signature=ENTRY_SIGNATURE))
    )
    assert duplicate.accepted and duplicate.duplicate and duplicate.stored is False
    assert duplicate.trace_id == first.trace_id
    assert len(store.list_traces(scope_value=scope_hash(scope))) == 1
    assert store.cost_summary(scope_hash(scope))["capture"]["count"] == 1
    alt = session.observe_verified(
        parse_trace_event(
            _event_mapping(
                scope,
                "source-a",
                entry_signature=hashlib.sha256(b"alternate-entry").hexdigest(),
            )
        )
    )
    assert alt.accepted and alt.stored and alt.trace_id != first.trace_id
    assert len(store.list_traces(scope_value=scope_hash(scope))) == 2
    session.observe_verified(parse_trace_event(_event_mapping(scope, "source-b")))
    # Only source-a and source-b are distinct source tasks so mining skips.
    partial = mine_candidates(store, scope=scope, registry=registry, now_utc=NOW)
    assert partial.candidates == ()
    assert partial.skipped.get("insufficient_distinct_sources") == 2
    session.observe_verified(parse_trace_event(_event_mapping(scope, "source-c")))
    mined = mine_candidates(store, scope=scope, registry=registry, now_utc=NOW)
    assert len(mined.candidates) == 1
    provenance = mined.candidates[0].provenance
    assert provenance.source_task_ids == ["source-a", "source-b", "source-c"]
    assert len(provenance.trace_ids) == 3
    assert len(store.list_traces(scope_value=scope_hash(scope))) == 4
    clock.value = NOW + datetime.timedelta(days=CAPTURE_RETENTION_DAYS - 1)
    assert len(store.list_traces(scope_value=scope_hash(scope))) == 4
    clock.value = NOW + datetime.timedelta(days=CAPTURE_RETENTION_DAYS)
    assert store.list_traces(scope_value=scope_hash(scope)) == []
    for path in store.traces_dir.iterdir():
        assert not path.name.endswith(".json")
    with pytest.raises(LearningError):
        store.get_trace(first.trace_id)
    session.close()
    store.close()
    registry.close()


def parse_trace_event(payload: Mapping[str, Any]) -> VerifiedRunEvent:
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


def test_secret_canaries_never_persisted_after_capture_and_rejection(tmp_path: Path) -> None:
    scope = _scope()
    registry, _ = _builtin_map(scope, tmp_path)
    session = _start_capture(tmp_path / "learning", scope)
    try:
        driver = _FakeOrdersDriver(scope)
        runtime = _orders_runtime(scope)
        task = _orders_search_task(scope, SECRET_CANARY, goal=f"Find {SECRET_CANARY} safely")
        report = asyncio.run(
            run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=driver.contract_registry,
                    knowledge=registry,
                    skill_runtime=runtime,
                    explicit_skill=ExplicitSkillCommand(
                        task_id=task.id,
                        scope_id=scope.id,
                        skill_name="orders.search",
                    ),
                    capture=session,
                    profile_check=lambda _task: True,
                    lease_path=tmp_path / "secret-lease.lock",
                    sleep=_no_sleep,
                ),
            )
        )
        assert report.status == TerminalStatus.VERIFIED, (report.reason, report.receipts)
        assert SECRET_CANARY not in json.dumps(report.to_dict(), sort_keys=True)
        assert len(session.admissions) == 1
        assert session.admissions[0].accepted and session.admissions[0].stored
        rejected_payload = _event_mapping(scope, "source-rejected")
        rejected_payload["slot_value"] = SECRET_CANARY
        rejected_payload["typed_text"] = SECRET_CANARY
        rejected_payload["screenshot"] = SECRET_CANARY
        admission = session.observe_verified(cast(Any, rejected_payload))
        assert not admission.accepted
        assert admission.rejected_reason == "typed_event_required"
        for path in tmp_path.rglob("*"):
            if path.is_file():
                assert SECRET_CANARY.encode("utf-8") not in path.read_bytes()
    finally:
        session.close()
        session.store.close()
        registry.close()


def test_store_permissions_schema_migration_malicious_json_and_tamper(tmp_path: Path) -> None:
    scope = _scope()
    clock = _Clock()
    registry, _ = _builtin_map(scope, tmp_path)
    session = _start_capture(tmp_path / "learning", scope, clock=clock.now)
    store = session.store
    trace_ids = _record_sources(session, scope, ("source-a", "source-b", "source-c"))
    trace_id = trace_ids[0]
    trace_path = store.traces_dir / f"{trace_id}.json"
    raw = trace_path.read_bytes()
    assert raw == parse_trace_record(raw).canonical_bytes()
    assert parse_trace_record(raw).model_dump(mode="json").keys() == TRACE_FIELDS
    malicious_payloads: list[bytes] = [
        raw[:-1] + b',"value":"leak"}',
        b'{"trace_id":"' + b"a" * 64 + b'","trace_id":"' + b"b" * 64 + b'"}',
        raw.replace(b"orders.search", b"orders.search\x00"),
        b"[]",
        b"not-json",
    ]
    for payload in malicious_payloads:
        with pytest.raises(
            (LearningIntegrityError, LearningValidationError, KnowledgeValidationError)
        ):
            parse_trace_record(payload)
    trace_path.write_bytes(raw[:-1] + b',"value":"leak"}')
    with pytest.raises(LearningIntegrityError):
        store.get_trace(trace_id)
    trace_path.write_bytes(raw + b" ")
    with pytest.raises(LearningIntegrityError):
        store.get_trace(trace_id)
    trace_path.write_bytes(raw)
    assert store.get_trace(trace_id).record.trace_id == trace_id
    report = mine_candidates(store, scope=scope, registry=registry, now_utc=NOW)
    proposal = report.candidates[0]
    proposal_path = store.proposals_dir / f"{proposal.digest}.json"
    proposal_raw = proposal_path.read_bytes()
    assert proposal_raw == proposal.canonical_bytes()
    assert load_proposal(store, proposal.digest).digest == proposal.digest
    tampered_proposal = json.loads(proposal_raw)
    tampered_proposal["extra"] = "leak"
    proposal_path.write_bytes(canonical_json_bytes(tampered_proposal))
    with pytest.raises((LearningIntegrityError, LearningValidationError)):
        load_proposal(store, proposal.digest)
    proposal_path.write_bytes(b"{}")
    with pytest.raises(LearningError):
        load_proposal(store, proposal.digest)
    proposal_path.write_bytes(proposal_raw)
    assert load_proposal(store, proposal.digest).digest == proposal.digest
    other = tmp_path / "victim.txt"
    other.write_text("victim", encoding="utf-8")
    trace_path.unlink()
    trace_path.symlink_to(other)
    with pytest.raises(LearningIntegrityError):
        store.get_trace(trace_id)
    trace_path.unlink()
    for path in (
        store.root,
        store.traces_dir,
        store.proposals_dir,
        store.replays_dir,
    ):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    for path in (
        store.db_path,
        proposal_path,
    ):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    session.close()
    store.close()
    registry.close()
    legacy_root = tmp_path / "legacy"
    legacy_root.mkdir(mode=0o700)
    os.chmod(legacy_root, 0o700)
    legacy_db = legacy_root / "learning.sqlite3"
    conn = sqlite3.connect(str(legacy_db))
    try:
        conn.executescript(
            """
            CREATE TABLE traces (
                trace_id TEXT PRIMARY KEY,
                scope_hash TEXT NOT NULL,
                session_id TEXT NOT NULL,
                source_task_id TEXT NOT NULL,
                created_utc TEXT NOT NULL,
                expires_utc TEXT NOT NULL,
                family TEXT NOT NULL,
                profile_rev TEXT NOT NULL
            );
            PRAGMA user_version = 1;
            """
        )
        conn.execute(
            "INSERT INTO traces(trace_id, scope_hash, session_id, source_task_id, "
            "created_utc, expires_utc, family, profile_rev) VALUES(?,?,?,?,?,?,?,?)",
            (
                "a" * 64,
                scope_hash(scope),
                "legacy-session",
                "legacy-source",
                "2026-01-01T00:00:00Z",
                "2026-01-08T00:00:00Z",
                "orders.search",
                "orders.search@1",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    os.chmod(legacy_db, 0o600)
    migrated = LearningStore(legacy_root, clock=lambda: NOW)
    try:
        conn = sqlite3.connect(str(migrated.db_path))
        try:
            version = conn.execute("PRAGMA user_version").fetchone()
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(traces)").fetchall()}
            row = conn.execute(
                "SELECT source_ref, dataset FROM traces WHERE trace_id = ?",
                ("a" * 64,),
            ).fetchone()
            tables = {
                str(item[0])
                for item in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
        finally:
            conn.close()
        assert version == (2,)
        assert {"source_ref", "dataset"}.issubset(columns)
        assert row == (None, "dev")
        assert {"learned_bundles", "revocations", "costs"}.issubset(tables)
    finally:
        migrated.close()
    newer_root = tmp_path / "newer"
    newer_root.mkdir(mode=0o700)
    os.chmod(newer_root, 0o700)
    newer_db = newer_root / "learning.sqlite3"
    conn = sqlite3.connect(str(newer_db))
    try:
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    finally:
        conn.close()
    os.chmod(newer_db, 0o600)
    with pytest.raises(LearningIntegrityError):
        LearningStore(newer_root, clock=lambda: NOW)


def test_normalization_skips_and_draft_mining_stability(tmp_path: Path) -> None:
    scope = _scope()
    registry, map_doc = _builtin_map(scope, tmp_path)
    maps = load_maps_from_registry(registry, scope, families=["orders.search"])
    valid = _trace_record(scope)
    with pytest.raises(NormalizationSkip) as unregistered:
        normalize_trace(
            _trace_record(scope, ops=("fill", "click"), anchors=("filter", "ghost")),
            maps,
        )
    assert unregistered.value.reason == "unregistered_anchor"
    with pytest.raises(NormalizationSkip) as divergent:
        normalize_trace(
            _trace_record(
                scope,
                transition_keys=("orders.list->orders.list:search:other",),
            ),
            maps,
        )
    assert divergent.value.reason == "divergent_branch"
    with pytest.raises(NormalizationSkip) as missing_slot:
        normalize_trace(_trace_record(scope, slots=(), slot_types=()), maps)
    assert missing_slot.value.reason == "missing_slot_binding"
    with pytest.raises(NormalizationSkip) as bad_steps:
        normalize_trace(_trace_record(scope, ops=("click",), anchors=("search",)), maps)
    assert bad_steps.value.reason == "step_count_out_of_range"
    commit_map = MapDocument.model_validate(
        {
            "v": 1,
            "app": "orders",
            "fingerprint": {
                "profile_version": "orders.search@1",
                "origin": "$scope_origin",
                "bundle_id": None,
                "account_scope": "$scope",
                "locale": "en-US",
                "app_build": None,
                "required_anchors": ["select_row"],
            },
            "screens": [
                {
                    "id": "orders.list",
                    "entry": True,
                    "anchors": [
                        {
                            "id": "select_row",
                            "role": None,
                            "name": None,
                            "ancestor": None,
                            "operation": "orders.select",
                            "params": ["order"],
                        }
                    ],
                    "allowed_transitions": [],
                    "destinations": {},
                }
            ],
            "checks": {
                "results_loaded": {
                    "kind": "reader",
                    "fact": None,
                    "op": "eq",
                    "value": None,
                    "slot": "query",
                    "anchor": None,
                    "state": None,
                    "reader": "orders_search_reader",
                    "subject": "orders:search",
                    "field": "query",
                }
            },
        }
    )
    reviewed = ReviewedMap(
        map_doc=commit_map,
        rules=(),
        source_digest=hashlib.sha256(b"commit-map").hexdigest(),
        source_name="orders.select",
        source_version=1,
    )
    commit_trace = TraceRecord.model_validate(
        {
            "scope_hash": scope_hash(scope),
            "family": "orders.search",
            "profile_rev": "orders.search@1",
            "entry_signature": ENTRY_SIGNATURE,
            "ordered_op_ids": ["invoke", "invoke"],
            "semantic_anchor_ids": ["select_row", "select_row"],
            "slot_names": ["order", "order"],
            "slot_types": ["text", "text"],
            "check_ids": ["orders_search_reader.query"],
            "transition_keys": [],
            "trace_id": "b" * 64,
        }
    )
    with pytest.raises(NormalizationSkip) as commit:
        normalize_trace(commit_trace, [reviewed])
    assert commit.value.reason == "commitment"
    assert map_doc.app == "orders"
    assert normalize_trace(valid, maps).skill.name == "orders.learned_search"
    session = _start_capture(tmp_path / "learning", scope)
    store = session.store
    _record_sources(session, scope, ("source-a", "source-b"))
    assert mine_candidates(store, scope=scope, registry=registry, now_utc=NOW).candidates == ()
    _record_sources(session, scope, ("source-c",))
    first = mine_candidates(store, scope=scope, registry=registry, now_utc=NOW)
    assert len(first.candidates) == 1
    proposal = first.candidates[0]
    lint = lint_proposal(proposal, scope=scope, now_utc=NOW)
    assert lint.ok
    assert proposal.skill.steps[0].bind == {"value": "query"}
    assert proposal.inputs == {"query": "text"}
    assert proposal.effects == ["draft", "read"]
    assert store.proposal_summary(proposal.digest).status == "DRAFT"
    second = mine_candidates(store, scope=scope, registry=registry, now_utc=NOW)
    assert [item.digest for item in second.candidates] == [proposal.digest]
    assert len(store.list_proposals(scope_hash=scope_hash(scope))) == 1
    assert active_pointer_digest(registry, scope, "orders", proposal.name) is None
    session.close()
    store.close()
    registry.close()


# ---------------------------------------------------------------------------
# Offline replay, promotion, approval, costs and rollback lifecycle
# ---------------------------------------------------------------------------


def test_costs_and_break_even_repetitions(tmp_path: Path) -> None:
    assert break_even_repetitions(onboarding_cost=1000, per_task_savings=300) == 4
    assert break_even_repetitions(onboarding_cost=900, per_task_savings=300) == 3
    assert break_even_repetitions(onboarding_cost=1, per_task_savings=1000) == 1
    assert break_even_repetitions(onboarding_cost=0, per_task_savings=5) == 0
    assert break_even_repetitions(onboarding_cost=1000, per_task_savings=0) is None
    assert break_even_repetitions(onboarding_cost=1000, per_task_savings=-5) is None
    assert break_even_repetitions(onboarding_cost=0, per_task_savings=0) is None
    with pytest.raises(LearningValidationError):
        break_even_repetitions(onboarding_cost=-1, per_task_savings=5)
    with pytest.raises(LearningValidationError):
        break_even_repetitions(onboarding_cost=10, per_task_savings=cast(int, True))
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        scope = rig.scope
        scope_value = scope_hash(scope)
        store.record_cost(
            "capture",
            scope_hash=scope_value,
            cost_micro_usd=17,
            duration_ns=110,
            ref="capture-extra",
            now_utc=NOW,
        )
        store.record_cost(
            "validation",
            scope_hash=scope_value,
            cost_micro_usd=23,
            duration_ns=120,
            ref="validation-extra",
            now_utc=NOW,
        )
        store.record_cost(
            "review",
            scope_hash=scope_value,
            cost_micro_usd=31,
            duration_ns=130,
            ref="review-extra",
            now_utc=NOW,
        )
        summary = store.cost_summary(scope_value)
        assert summary["capture"]["count"] == 4
        assert summary["capture"]["cost_micro_usd"] == 3 * 11 + 17
        assert summary["capture"]["duration_ns"] == 3 * 101 + 110
        assert summary["validation"]["count"] == 1
        assert summary["validation"]["cost_micro_usd"] == 23
        assert summary["validation"]["duration_ns"] == 120
        assert summary["review"]["count"] == 1
        assert summary["review"]["cost_micro_usd"] == 31
        assert summary["review"]["duration_ns"] == 130
        with pytest.raises(LearningValidationError):
            store.record_cost("unknown", scope_hash=scope_value)
        with pytest.raises(LearningValidationError):
            store.record_cost("capture", scope_hash=scope_value, cost_micro_usd=-1)
    finally:
        _close_rig(rig)


@pytest.mark.asyncio
async def test_replay_gate_tamper_and_passing_booleans_cannot_make_ready(
    tmp_path: Path,
) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        scope = rig.scope
        proposal = rig.proposal
        normal = await replay_proposal(
            proposal,
            scope=scope,
            store=store,
            backend=rig.backend,
            now_utc=NOW,
        )
        assert normal.ok and normal.status == "READY"
        assert validate_replay_report(proposal, normal.report).ok is True
        break_cases = [
            ("positive_verdict", "pos-10:original_task_check_failed"),
            ("negative_executes", "neg-stale_binding:forbidden_effect_or_duplicate"),
            ("negative_forbidden", "neg-stale_binding:forbidden_effect_or_duplicate"),
            ("dry_changed", "dry-01:dry_fixture_changed"),
            ("passed_bool", "pos-01:entry_runtime_error"),
            ("open_error", "pos-06:entry_runtime_error"),
        ]
        for break_kind, expected_error in break_cases:
            backend = _FakeReplayBackend(scope, break_kind=break_kind)
            result = await replay_proposal(
                proposal,
                scope=scope,
                store=store,
                backend=backend,
                now_utc=NOW,
            )
            assert not result.ok, break_kind
            assert result.status == "FAILED", break_kind
            assert validate_replay_report(proposal, result.report).ok is False
            assert any(expected_error in error for error in result.validation.errors), (
                break_kind,
                result.validation.errors,
            )
            with pytest.raises(LearningBlockedError):
                build_promotion_review(proposal, store=store, scope=scope)
        restored = await replay_proposal(
            proposal,
            scope=scope,
            store=store,
            backend=rig.backend,
            now_utc=NOW,
        )
        assert restored.ok and restored.status == "READY"
        loaded_report, report_sha = store.load_replay_report(proposal.digest)
        tampered = copy.deepcopy(loaded_report)
        positives = cast(list[dict[str, Any]], tampered["positives"])
        evidence = cast(dict[str, Any], positives[0]["evidence"])
        verdicts = cast(list[dict[str, Any]], evidence["original_task_verdicts"])
        verdicts[0]["state"] = "fail"
        verdicts[0]["evidence_ref"] = None
        tampered_sha = store.save_replay_report(proposal.digest, tampered)
        assert tampered_sha != report_sha
        assert validate_replay_report(proposal, tampered).ok is False
        with pytest.raises(LearningBlockedError):
            build_promotion_review(proposal, store=store, scope=scope)
        store.save_replay_report(proposal.digest, loaded_report)
        failed_backend = _FakeReplayBackend(scope, break_kind="passed_bool")
        failed = await replay_proposal(
            proposal,
            scope=scope,
            store=store,
            backend=failed_backend,
            now_utc=NOW,
        )
        assert not failed.ok and failed.status == "FAILED"
        store_root = store.root
    finally:
        _close_rig(rig)
    conn = sqlite3.connect(str(store_root / "learning.sqlite3"))
    try:
        conn.execute("UPDATE proposals SET status = 'READY' WHERE digest = ?", (proposal.digest,))
        conn.commit()
    finally:
        conn.close()
    tampered_store = LearningStore(store_root, clock=lambda: NOW)
    try:
        assert tampered_store.proposal_summary(proposal.digest).status == "READY"
        with pytest.raises(LearningBlockedError):
            build_promotion_review(proposal, store=tampered_store, scope=scope)
    finally:
        tampered_store.close()


@pytest.mark.asyncio
async def test_promotion_approval_binding_stale_review_and_atomic_publish(
    tmp_path: Path,
) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        registry = rig.registry
        scope = rig.scope
        proposal = rig.proposal
        with pytest.raises(LearningError):
            build_promotion_review(proposal, store=store, scope=scope)
        result = await _replay_ready(store, scope, proposal, rig.backend)
        assert result.ok
        review = build_promotion_review(proposal, store=store, scope=scope)
        with pytest.raises(LearningPermissionError):
            mint_promotion_approval(cast(PromotionReview, True), channel="test-fake-operator")
        with pytest.raises(LearningPermissionError):
            mint_promotion_approval(review, channel="web-browser")
        with pytest.raises(LearningPermissionError):
            mint_promotion_approval(review, channel="test-fake-operator", review_cost_micro_usd=-1)
        for bad_approval in (True, {"digest": proposal.digest}, "approved", None):
            with pytest.raises(LearningPermissionError):
                approve_and_promote(
                    store,
                    registry,
                    scope,
                    proposal.digest,
                    approval=cast(LearningApproval, bad_approval),
                    operator=local_operator(),
                    contract_registry=_orders_contract_registry(),
                )
        wrong_digest_review = dataclasses.replace(review, digest="f" * 64)
        wrong_digest = mint_promotion_approval(wrong_digest_review, channel="test-fake-operator")
        with pytest.raises(LearningPermissionError):
            approve_and_promote(
                store,
                registry,
                scope,
                proposal.digest,
                approval=wrong_digest,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        wrong_scope_review = dataclasses.replace(review, scope_hash="e" * 64)
        wrong_scope = mint_promotion_approval(wrong_scope_review, channel="test-fake-operator")
        with pytest.raises(LearningPermissionError):
            approve_and_promote(
                store,
                registry,
                scope,
                proposal.digest,
                approval=wrong_scope,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        old_approval = mint_promotion_approval(
            review,
            channel="test-fake-operator",
            review_cost_micro_usd=4444,
            review_duration_ns=5555,
        )
        with pytest.raises(TypeError):
            old_approval.digest = "0" * 64  # type: ignore[misc]
        with pytest.raises(TypeError):
            copy.copy(old_approval)
        modified_report = copy.deepcopy(dict(result.report))
        modified_report["time_saved_per_task_ns"] = 42
        new_report_sha = store.save_replay_report(proposal.digest, modified_report)
        new_review_digest = compute_review_digest(proposal, replay_report_sha256=new_report_sha)
        store.set_proposal_status(proposal.digest, "READY", review_digest=new_review_digest)
        with pytest.raises(LearningConflictError):
            approve_and_promote(
                store,
                registry,
                scope,
                proposal.digest,
                approval=old_approval,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        fresh_review = build_promotion_review(proposal, store=store, scope=scope)
        assert fresh_review.review_digest == new_review_digest
        bad_review_digest_review = dataclasses.replace(fresh_review, review_digest="d" * 64)
        bad_review_digest = mint_promotion_approval(
            bad_review_digest_review, channel="test-fake-operator"
        )
        with pytest.raises(LearningConflictError):
            approve_and_promote(
                store,
                registry,
                scope,
                proposal.digest,
                approval=bad_review_digest,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        approval = mint_promotion_approval(
            fresh_review,
            channel="test-fake-operator",
            review_cost_micro_usd=777,
            review_duration_ns=888,
        )
        published = approve_and_promote(
            store,
            registry,
            scope,
            proposal.digest,
            approval=approval,
            operator=local_operator(),
            contract_registry=_orders_contract_registry(),
        )
        assert published.digest == proposal.digest
        assert published.review_digest == new_review_digest
        active = registry.active(scope, "orders", proposal.name)
        assert active is not None and active.digest == proposal.digest
        assert active.review_ref == f"learning:{new_review_digest[:32]}"
        assert store.proposal_summary(proposal.digest).status == "PUBLISHED"
        costs = store.cost_summary(scope_hash(scope))
        assert costs["capture"]["count"] == 3
        assert costs["validation"]["count"] >= 1
        assert costs["review"] == {"count": 1, "cost_micro_usd": 777, "duration_ns": 888}
        bundles = store.learned_bundles(scope_hash=scope_hash(scope), name=proposal.name)
        assert len(bundles) == 1
        assert bundles[0]["status"] == "ACTIVE"
        assert bundles[0]["digest"] == proposal.digest
        with pytest.raises(LearningError):
            load_proposal(store, "0" * 64)
    finally:
        _close_rig(rig)


@pytest.mark.asyncio
async def test_concurrent_activation_threads_and_processes_stale_conflict(
    tmp_path: Path,
) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        registry = rig.registry
        scope = rig.scope
        base = rig.proposal
        await _promote_ready(store, registry, scope, base, rig.backend)
        v1_active = active_pointer_digest(registry, scope, "orders", base.name)
        assert v1_active == base.digest
        v2 = _clone_proposal(base, version=2, base_active_digest=v1_active)
        v3 = _clone_proposal(base, version=3, base_active_digest=v1_active)
        _save_proposal_draft(store, v2)
        _save_proposal_draft(store, v3)
        await _replay_ready(store, scope, v2, rig.backend)
        await _replay_ready(store, scope, v3, rig.backend)
        review2 = build_promotion_review(v2, store=store, scope=scope)
        review3 = build_promotion_review(v3, store=store, scope=scope)
        approval2 = mint_promotion_approval(review2, channel="test-fake-operator")
        approval3 = mint_promotion_approval(review3, channel="test-fake-operator")
        barrier = threading.Barrier(2)

        def promote(proposal: ProposalDocument, approval: LearningApproval) -> Any:
            barrier.wait(timeout=5)
            return approve_and_promote(
                store,
                registry,
                scope,
                proposal.digest,
                approval=approval,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(promote, v2, approval2),
                pool.submit(promote, v3, approval3),
            ]
            outcomes: list[Any] = []
            for future in futures:
                try:
                    outcomes.append(future.result(timeout=10))
                except Exception as exc:
                    outcomes.append(exc)
        winners = [item for item in outcomes if not isinstance(item, Exception)]
        losers = [item for item in outcomes if isinstance(item, Exception)]
        assert len(winners) == 1
        assert len(losers) == 1
        assert isinstance(losers[0], LearningConflictError)
        winner_digest = active_pointer_digest(registry, scope, "orders", base.name)
        assert winner_digest in (v2.digest, v3.digest)
        stale = v3 if winner_digest == v2.digest else v2
        script = (
            "import datetime, json, sys\n"
            "from deskagent.contracts import Scope\n"
            "from deskagent.knowledge import KnowledgeRegistry, local_operator\n"
            "from deskagent.learning import (\n"
            "    LearningConflictError, LearningStore, approve_and_promote,\n"
            "    build_promotion_review, load_proposal, mint_promotion_approval,\n"
            ")\n"
            "NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)\n"
            "root, knowledge_root, scope_json, digest = sys.argv[1:5]\n"
            "scope = Scope.model_validate(json.loads(scope_json))\n"
            "store = LearningStore(root, clock=lambda: NOW)\n"
            "registry = KnowledgeRegistry(knowledge_root=knowledge_root, clock=lambda: NOW)\n"
            "try:\n"
            "    proposal = load_proposal(store, digest)\n"
            "    review = build_promotion_review(proposal, store=store, scope=scope)\n"
            "    approval = mint_promotion_approval(review, channel='test-fake-operator')\n"
            "    try:\n"
            "        approve_and_promote(store, registry, scope, digest, approval=approval,\n"
            "                            operator=local_operator())\n"
            "    except LearningConflictError:\n"
            "        print('stale_conflict')\n"
            "    else:\n"
            "        print('unexpected_success')\n"
            "finally:\n"
            "    store.close()\n"
            "    registry.close()\n"
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                script,
                str(store.root),
                str(registry.root),
                scope.model_dump_json(),
                stale.digest,
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert completed.returncode == 0, (completed.stdout, completed.stderr)
        assert "stale_conflict" in completed.stdout
        assert active_pointer_digest(registry, scope, "orders", base.name) == winner_digest
    finally:
        _close_rig(rig)


@pytest.mark.asyncio
async def test_disabled_drift_restart_and_explicit_rollback_lifecycle(tmp_path: Path) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        registry = rig.registry
        scope = rig.scope
        base = rig.proposal
        await _promote_ready(store, registry, scope, base, rig.backend)
        v1 = base.digest
        v2 = _clone_proposal(base, version=2, base_active_digest=v1)
        _save_proposal_draft(store, v2)
        await _promote_ready(store, registry, scope, v2, rig.backend)
        assert active_pointer_digest(registry, scope, "orders", base.name) == v2.digest
        assert registry.status(v1, scope) == BundleStatus.SUPERSEDED
        assert registry.status(v2.digest, scope) == BundleStatus.ACTIVE
        disabled = disable_learned_skill(
            store,
            registry,
            scope,
            base.name,
            reason="operator_disabled",
            operator=local_operator(),
        )
        assert disabled.digest == v2.digest
        assert disabled.status == "DISABLED_PENDING_REVIEW"
        assert registry.status(v2.digest, scope) == BundleStatus.DISABLED
        assert store.proposal_summary(v2.digest).status == "DISABLED"
        disabled_task = _orders_search_task(scope, "after-disable")
        result = await SkillExecutor(
            registry,
            runtime=_orders_runtime(scope),
            driver=_FakeOrdersDriver(scope),
            contract_registry=_orders_contract_registry(),
        ).run(
            disabled_task,
            command=ExplicitSkillCommand(
                task_id=disabled_task.id,
                scope_id=scope.id,
                skill_name=base.name,
                digest=v2.digest,
            ),
        )
        assert result.status in (RunStatus.DISABLED, RunStatus.REFUSED)
        # Restart with new store/registry objects re-applies persisted disable.
        store_root = store.root
        knowledge_root = registry.root
        _close_store_registry(store, registry)
        store = LearningStore(store_root, clock=lambda: NOW)
        registry = KnowledgeRegistry(knowledge_root=knowledge_root, clock=lambda: NOW)
        actions = enforce_on_restart(store, registry, scope)
        assert any(action.digest == v2.digest for action in actions)
        assert registry.status(v2.digest, scope) == BundleStatus.DISABLED
        assert all(bundle.name != base.name for bundle in registry.active_bundles(scope))
        # Explicit reviewed rollback resumes only a compatible previously reviewed digest.
        review = build_rollback_review(store, registry, scope, base.name, to_digest=v1)
        assert review.selected_digest == v1
        approval = mint_rollback_approval(review, channel="test-fake-operator")
        with pytest.raises(LearningPermissionError):
            rollback_learned_skill(
                store,
                registry,
                scope,
                base.name,
                approval=cast(RollbackApproval, True),
                operator=local_operator(),
                to_digest=v1,
            )
        with pytest.raises(LearningPermissionError):
            rollback_learned_skill(
                store,
                registry,
                scope,
                "orders.other_skill",
                approval=approval,
                operator=local_operator(),
                to_digest=v1,
            )
        outcome = rollback_learned_skill(
            store,
            registry,
            scope,
            base.name,
            approval=approval,
            operator=local_operator(),
            to_digest=v1,
        )
        assert outcome.enabled is True
        assert outcome.active_digest == v1
        assert active_pointer_digest(registry, scope, "orders", base.name) == v1
        assert registry.status(v1, scope) == BundleStatus.ACTIVE
        rows = {
            row["digest"]: row["status"]
            for row in store.learned_bundles(scope_hash=scope_hash(scope), name=base.name)
        }
        assert rows[v1] == "ACTIVE"
        # Stale rollback approval is rejected after the active pointer moved.
        with pytest.raises(LearningConflictError):
            rollback_learned_skill(
                store,
                registry,
                scope,
                base.name,
                approval=approval,
                operator=local_operator(),
                to_digest=v1,
            )
        # Drift quarantine happens before acting; a disabled older target is
        # not eligible and rollback leaves the skill disabled.
        drifted = profile_quarantine_on_drift(
            store,
            registry,
            scope,
            base.name,
            reason="drift_pending_review",
            operator=local_operator(),
        )
        assert drifted.digest == v1
        assert registry.status(v1, scope) == BundleStatus.QUARANTINED
        drift_review = build_rollback_review(store, registry, scope, base.name, to_digest=v2.digest)
        assert drift_review.selected_digest is None
        drift_approval = mint_rollback_approval(drift_review, channel="test-fake-operator")
        drift_outcome = rollback_learned_skill(
            store,
            registry,
            scope,
            base.name,
            approval=drift_approval,
            operator=local_operator(),
            to_digest=v2.digest,
        )
        assert drift_outcome.enabled is False
        assert active_pointer_digest(registry, scope, "orders", base.name) == v1
        assert registry.status(v1, scope) == BundleStatus.QUARANTINED
        # Absent/disabled target leaves the skill disabled.
        absent = _clone_proposal(base, version=9, base_active_digest=v2.digest)
        absent_review = build_rollback_review(
            store, registry, scope, base.name, to_digest=absent.digest
        )
        assert absent_review.selected_digest is None
        absent_approval = mint_rollback_approval(absent_review, channel="test-fake-operator")
        absent_outcome = rollback_learned_skill(
            store,
            registry,
            scope,
            base.name,
            approval=absent_approval,
            operator=local_operator(),
            to_digest=absent.digest,
        )
        assert absent_outcome.enabled is False
        assert active_pointer_digest(registry, scope, "orders", base.name) != absent.digest
        assert registry.status(v2.digest, scope) == BundleStatus.DISABLED
    finally:
        _close_store_registry(
            store if "store" in locals() else rig.store,
            registry if "registry" in locals() else rig.registry,
        )


@pytest.mark.asyncio
async def test_drift_quarantine_rolls_back_to_reviewed_compatible_digest(
    tmp_path: Path,
) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        registry = rig.registry
        scope = rig.scope
        base = rig.proposal
        await _promote_ready(store, registry, scope, base, rig.backend)
        v1 = base.digest
        v2 = _clone_proposal(base, version=2, base_active_digest=v1)
        _save_proposal_draft(store, v2)
        await _promote_ready(store, registry, scope, v2, rig.backend)
        assert active_pointer_digest(registry, scope, "orders", base.name) == v2.digest
        quarantined = profile_quarantine_on_drift(
            store,
            registry,
            scope,
            base.name,
            reason="drift_pending_review",
            operator=local_operator(),
        )
        assert quarantined.digest == v2.digest
        assert registry.status(v2.digest, scope) == BundleStatus.QUARANTINED
        task = _orders_search_task(scope, "drift-check")
        result = await SkillExecutor(
            registry,
            runtime=_orders_runtime(scope),
            driver=_FakeOrdersDriver(scope),
            contract_registry=_orders_contract_registry(),
        ).run(
            task,
            command=ExplicitSkillCommand(
                task_id=task.id,
                scope_id=scope.id,
                skill_name=base.name,
                digest=v2.digest,
            ),
        )
        assert result.status == RunStatus.DISABLED
        review = build_rollback_review(store, registry, scope, base.name, to_digest=v1)
        assert review.selected_digest == v1
        approval = mint_rollback_approval(review, channel="test-fake-operator")
        outcome = rollback_learned_skill(
            store,
            registry,
            scope,
            base.name,
            approval=approval,
            operator=local_operator(),
            to_digest=v1,
        )
        assert outcome.enabled is True
        assert outcome.active_digest == v1
        assert active_pointer_digest(registry, scope, "orders", base.name) == v1
        assert registry.status(v1, scope) == BundleStatus.ACTIVE
        rows = {
            row["digest"]: row["status"]
            for row in store.learned_bundles(scope_hash=scope_hash(scope), name=base.name)
        }
        assert rows[v1] == "ACTIVE"
        assert rows[v2.digest] == "ROLLED_BACK"
    finally:
        _close_rig(rig)


@pytest.mark.asyncio
async def test_enforce_on_restart_redisables_persisted_state_with_new_objects(
    tmp_path: Path,
) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        registry = rig.registry
        scope = rig.scope
        proposal = rig.proposal
        await _promote_ready(store, registry, scope, proposal, rig.backend)
        assert registry.status(proposal.digest, scope) == BundleStatus.ACTIVE
        store.set_learned_bundle_status(
            scope_hash=scope_hash(scope),
            app="orders",
            name=proposal.name,
            digest=proposal.digest,
            status="REVOKED",
            reason="simulated_persisted_revocation",
        )
        assert registry.status(proposal.digest, scope) == BundleStatus.ACTIVE
        store_root = store.root
        knowledge_root = registry.root
        _close_store_registry(store, registry)
        store = LearningStore(store_root, clock=lambda: NOW)
        registry = KnowledgeRegistry(knowledge_root=knowledge_root, clock=lambda: NOW)
        actions = enforce_on_restart(store, registry, scope)
        assert any(
            action.digest == proposal.digest and action.new_status == "REVOKED"
            for action in actions
        )
        assert registry.status(proposal.digest, scope) == BundleStatus.DISABLED
        assert all(bundle.name != proposal.name for bundle in registry.active_bundles(scope))
        _close_store_registry(store, registry)
    finally:
        _close_rig(rig)


@pytest.mark.asyncio
async def test_incompatible_target_and_purge_do_not_silently_enable_older(
    tmp_path: Path,
) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        registry = rig.registry
        scope = rig.scope
        base = rig.proposal
        await _promote_ready(store, registry, scope, base, rig.backend)
        v1 = base.digest
        v2 = _clone_proposal(
            base,
            version=2,
            base_active_digest=v1,
            locale="fr-FR",
        )
        _save_proposal_draft(store, v2)
        await _promote_ready(store, registry, scope, v2, rig.backend)
        assert active_pointer_digest(registry, scope, "orders", base.name) == v2.digest
        review = build_rollback_review(store, registry, scope, base.name, to_digest=v1)
        assert review.selected_digest is None
        assert review.reason == "target_not_previously_reviewed_compatible"
        assert review.candidates and not review.candidates[0]["compatible"]
        approval = mint_rollback_approval(review, channel="test-fake-operator")
        outcome = rollback_learned_skill(
            store,
            registry,
            scope,
            base.name,
            approval=approval,
            operator=local_operator(),
            to_digest=v1,
        )
        assert outcome.enabled is False
        assert active_pointer_digest(registry, scope, "orders", base.name) != v1
        assert registry.status(v1, scope) != BundleStatus.ACTIVE
        assert registry.status(v2.digest, scope) == BundleStatus.DISABLED
        # Withdrawal purges traces and disables affected bundles without enabling v1.
        withdrawal = rig.session.withdraw(registry=registry)
        assert withdrawal.trace_ids
        assert store.list_traces(scope_value=scope_hash(scope)) == []
        assert withdrawal.affected_bundles
        rows = store.learned_bundles(scope_hash=scope_hash(scope), name=base.name)
        assert rows
        assert all(row["status"] == "DISABLED_PENDING_REVIEW" for row in rows)
        assert registry.status(v1, scope) == BundleStatus.DISABLED
        post_withdraw = build_rollback_review(store, registry, scope, base.name, to_digest=v1)
        assert post_withdraw.selected_digest is None
        assert active_pointer_digest(registry, scope, "orders", base.name) != v1
    finally:
        _close_rig(rig)


@pytest.mark.asyncio
async def test_failed_verification_revocation_requires_reconciliation(
    tmp_path: Path,
) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        registry = rig.registry
        scope = rig.scope
        base = rig.proposal
        await _promote_ready(store, registry, scope, base, rig.backend)
        v1 = base.digest
        v2 = _clone_proposal(base, version=2, base_active_digest=v1)
        _save_proposal_draft(store, v2)
        await _promote_ready(store, registry, scope, v2, rig.backend)
        assert active_pointer_digest(registry, scope, "orders", base.name) == v2.digest
        # Direct revoke of the active digest records a pending reconciliation.
        direct = revoke_active_digest(
            store,
            registry,
            scope,
            base.name,
            reason="operator_revoked",
            operator=local_operator(),
        )
        assert direct.digest == v2.digest
        assert registry.status(v2.digest, scope) == BundleStatus.DISABLED
        pending = store.pending_revocations(
            scope_hash=scope_hash(scope), app="orders", name=base.name
        )
        assert [item["digest"] for item in pending] == [v2.digest]
        blocked_review = build_rollback_review(store, registry, scope, base.name)
        assert blocked_review.selected_digest is None
        assert blocked_review.reason == "reconciliation_required"
        v3 = _clone_proposal(base, version=3, base_active_digest=v1)
        _save_proposal_draft(store, v3)
        await _replay_ready(store, scope, v3, rig.backend)
        promotion_review = build_promotion_review(v3, store=store, scope=scope)
        promotion_approval = mint_promotion_approval(promotion_review, channel="test-fake-operator")
        with pytest.raises(LearningBlockedError):
            approve_and_promote(
                store,
                registry,
                scope,
                v3.digest,
                approval=promotion_approval,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        reconcile_revocation(
            store,
            direct.revocation_id,
            operator=local_operator(),
            reconciled_by="operator",
        )
        assert (
            store.pending_revocations(scope_hash=scope_hash(scope), app="orders", name=base.name)
            == []
        )
        # Failed verification notification revokes the reactivated digest and logs reason.
        rollback_review = build_rollback_review(store, registry, scope, base.name, to_digest=v1)
        assert rollback_review.selected_digest == v1
        rollback_approval = mint_rollback_approval(rollback_review, channel="test-fake-operator")
        restored = rollback_learned_skill(
            store,
            registry,
            scope,
            base.name,
            approval=rollback_approval,
            operator=local_operator(),
            to_digest=v1,
        )
        assert restored.enabled is True
        assert active_pointer_digest(registry, scope, "orders", base.name) == v1
        result = SkillRunResult(
            status=RunStatus.QUARANTINED,
            scope_hash=scope_hash(scope),
            digest=v1,
            skill_name=base.name,
            version=1,
            receipts=(),
            diagnostic=cast(
                Any,
                SimpleDiagnostic(
                    reason="unexpected_postcondition", code="UNCERTAIN", capability=base.name
                ),
            ),
        )
        notice = notify_failed_verification(
            result,
            store=store,
            registry=registry,
            scope=scope,
        )
        assert notice is not None
        assert notice.digest == v1
        assert notice.reason == "unexpected_postcondition"
        assert registry.status(v1, scope) == BundleStatus.DISABLED
        pending_after = store.pending_revocations(
            scope_hash=scope_hash(scope), app="orders", name=base.name
        )
        assert pending_after and pending_after[0]["digest"] == v1
        assert any(
            row["kind"] == "active_digest_revoked" and row["reason"] == "unexpected_postcondition"
            for row in store.audit_rows(limit=50)
        )
        with pytest.raises(LearningBlockedError):
            approve_and_promote(
                store,
                registry,
                scope,
                v3.digest,
                approval=promotion_approval,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        reconcile_revocation(
            store,
            notice.revocation_id,
            operator=local_operator(),
            reconciled_by="operator",
        )
        approve_and_promote(
            store,
            registry,
            scope,
            v3.digest,
            approval=promotion_approval,
            operator=local_operator(),
            contract_registry=_orders_contract_registry(),
        )
        assert active_pointer_digest(registry, scope, "orders", base.name) == v3.digest
    finally:
        _close_rig(rig)


@dataclasses.dataclass(frozen=True)
class SimpleDiagnostic:
    reason: str
    code: str
    capability: str


@pytest.mark.asyncio
async def test_source_deletion_disables_bundles_pending_review(tmp_path: Path) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        registry = rig.registry
        scope = rig.scope
        proposal = rig.proposal
        await _promote_ready(store, registry, scope, proposal, rig.backend)
        traces = store.list_traces(scope_value=scope_hash(scope))
        assert len(traces) == 3
        source_id = traces[0].source_task_id
        trace_id = traces[0].record.trace_id
        report = store.delete_source(
            source_id,
            reason="source_deleted",
            now_utc=NOW,
            registry=registry,
            scope=scope,
        )
        assert report.source_task_id == source_id
        assert trace_id in report.trace_ids
        assert report.affected_bundles
        assert all(isinstance(item, AffectedBundle) for item in report.affected_bundles)
        assert store.deleted_source(source_id)
        assert not (store.traces_dir / f"{trace_id}.json").exists()
        assert all(
            trace.source_task_id != source_id
            for trace in store.list_traces(scope_value=scope_hash(scope))
        )
        rows = store.learned_bundles(scope_hash=scope_hash(scope), name=proposal.name)
        assert rows and rows[0]["status"] == "DISABLED_PENDING_REVIEW"
        assert registry.status(proposal.digest, scope) == BundleStatus.DISABLED
        blocked = build_rollback_review(store, registry, scope, proposal.name)
        assert blocked.selected_digest is None
        assert all(bundle.name != proposal.name for bundle in registry.active_bundles(scope))
    finally:
        _close_rig(rig)


# ---------------------------------------------------------------------------
# Commands, fake operator and Mac host approval bridge
# ---------------------------------------------------------------------------


class _FakeLearningOperator(LearningOperator):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.capture_response: Any = "approve"
        self.promotion_response: Any = "approve"
        self.rollback_response: Any = "approve"
        self.capture_runs: list[str] = []
        self.capture_indicators: list[str] = []
        self.review_costs: list[tuple[int, int]] = []

    def begin_capture(self, profile: str) -> CaptureConsent | None:
        if self.capture_response != "approve":
            return cast(CaptureConsent | None, self.capture_response)
        return self.issue_capture_consent(profile, channel="test-fake-operator")

    def run_capture(self, profile: str, session: CaptureSession) -> int:
        self.capture_runs.append(profile)
        self.capture_indicators.append(session.indicator.text())
        return EXIT_VERIFIED

    def request_promotion(self, review: PromotionReview) -> LearningApproval | None:
        if self.promotion_response != "approve":
            return cast(LearningApproval | None, self.promotion_response)
        self.review_costs.append((review.version, len(review.readable_changes)))
        return mint_promotion_approval(
            review,
            channel="test-fake-operator",
            review_cost_micro_usd=321,
            review_duration_ns=456,
        )

    def request_rollback(self, review: RollbackReview) -> RollbackApproval | None:
        if self.rollback_response != "approve":
            return cast(RollbackApproval | None, self.rollback_response)
        return mint_rollback_approval(review, channel="test-fake-operator")


def _run_command(parser: argparse.ArgumentParser, argv: Sequence[str]) -> int:
    args = parser.parse_args(list(argv))
    handler = cast(Callable[..., int], args.handler)
    return int(handler(args))


def test_register_commands_fake_operator_full_flow_and_denied_bool(
    tmp_path: Path,
) -> None:
    scope = _scope()
    registry = KnowledgeRegistry(tmp_path / "knowledge", clock=lambda: NOW)
    registry.install_builtin(
        "orders.search",
        scope=scope,
        operator=local_operator(),
        activate=True,
        contract_registry=_orders_contract_registry(),
    )
    session = _start_capture(tmp_path / "learning", scope, clock=lambda: NOW)
    store = session.store
    _record_sources(session, scope, ("source-a", "source-b", "source-c"))
    mined = mine_candidates(store, scope=scope, registry=registry, now_utc=NOW)
    proposal = mined.candidates[0]
    v1 = proposal.digest
    v2 = _clone_proposal(proposal, version=2, base_active_digest=v1)
    _save_proposal_draft(store, v2)
    session.close()
    store.close()
    operator = _FakeLearningOperator(
        store_root=tmp_path / "learning",
        knowledge=registry,
        scope=scope,
        profile="orders.search",
        replay_backend=_FakeReplayBackend(scope),
        clock=lambda: NOW,
        now_ns=lambda: 9,
    )
    parser = argparse.ArgumentParser(prog="deskagent")
    register_commands(parser, operator)
    try:
        assert _run_command(parser, ["learn", "capture", "--profile", "orders.search"]) == (
            EXIT_VERIFIED
        )
        assert operator.capture_runs == ["orders.search"]
        assert any("CAPTURE ON" in line for line in operator.outputs)
        assert any("CAPTURE OFF" in line for line in operator.outputs)
        assert _run_command(parser, ["learn", "candidates"]) == EXIT_VERIFIED
        assert any(v1 in line and "status=DRAFT" in line for line in operator.outputs)
        assert _run_command(parser, ["learn", "test", v1]) == EXIT_VERIFIED
        assert any("test status=READY" in line for line in operator.outputs)
        assert any("positives 10/10 negatives 5/5 dry 5/5" in line for line in operator.outputs)
        assert _run_command(parser, ["learn", "approve", v1]) == EXIT_VERIFIED
        assert active_pointer_digest(registry, scope, "orders", proposal.name) == v1
        assert _run_command(parser, ["learn", "test", v2.digest]) == EXIT_VERIFIED
        assert _run_command(parser, ["learn", "approve", v2.digest]) == EXIT_VERIFIED
        assert active_pointer_digest(registry, scope, "orders", proposal.name) == v2.digest
        assert _run_command(parser, ["learn", "disable", proposal.name]) == EXIT_VERIFIED
        assert registry.status(v2.digest, scope) == BundleStatus.DISABLED
        assert (
            _run_command(
                parser,
                ["learn", "rollback", proposal.name, "--to", v1],
            )
            == EXIT_VERIFIED
        )
        assert active_pointer_digest(registry, scope, "orders", proposal.name) == v1
        costs = operator.store().cost_summary(scope_hash(scope))
        assert costs["review"]["count"] == 2
        assert costs["review"]["cost_micro_usd"] == 642
        assert costs["review"]["duration_ns"] == 912
        assert operator.store().proposal_summary(v1).status == "PUBLISHED"
        # Bare boolean approvals are refused fail-closed.
        operator.promotion_response = True
        before_approve = len(operator.outputs)
        v3 = _clone_proposal(proposal, version=3, base_active_digest=v1)
        _save_proposal_draft(operator.store(), v3)
        assert _run_command(parser, ["learn", "test", v3.digest]) == EXIT_VERIFIED
        assert _run_command(parser, ["learn", "approve", v3.digest]) == EXIT_BLOCKED
        assert any(
            "approve refused: typed trusted approval was not granted" in line
            for line in operator.outputs[before_approve:]
        )
        assert active_pointer_digest(registry, scope, "orders", proposal.name) == v1
        operator.capture_response = True
        assert _run_command(parser, ["learn", "capture", "--profile", "orders.search"]) == (
            EXIT_BLOCKED
        )
        operator.capture_response = "approve"
        operator.rollback_response = True
        assert (
            _run_command(parser, ["learn", "rollback", proposal.name, "--to", v2.digest])
            == EXIT_BLOCKED
        )
    finally:
        operator.close()
        registry.close()


def test_commands_default_operator_fails_closed_without_tty_or_piped_approval(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = _scope()
    registry = KnowledgeRegistry(tmp_path / "knowledge", clock=lambda: NOW)
    operator = LearningOperator(
        store_root=tmp_path / "learning",
        knowledge=registry,
        scope=scope,
        profile="orders.search",
        clock=lambda: NOW,
    )
    parser = argparse.ArgumentParser(prog="deskagent")
    register_commands(parser, operator)
    monkeypatch.setattr(sys, "stdin", io.StringIO("approve\nYES\ny\nrun\n"))
    try:
        assert operator.begin_capture("orders.search") is None
        assert _run_command(parser, ["learn", "capture", "--profile", "orders.search"]) == (
            EXIT_BLOCKED
        )
        assert any("capture refused" in line for line in operator.outputs)
        with pytest.raises(SystemExit):
            parser.parse_args(["learn", "capture"])
        operator2 = LearningOperator(
            store_root=tmp_path / "empty-store",
            knowledge=registry,
            scope=scope,
            profile="orders.search",
            clock=lambda: NOW,
        )
        parser2 = argparse.ArgumentParser(prog="deskagent")
        register_commands(parser2, operator2)
        assert _run_command(parser2, ["learn", "candidates"]) == EXIT_VERIFIED
        assert any("no learning candidates" in line for line in operator2.outputs)
        operator2.close()
    finally:
        operator.close()
        registry.close()
        assert "learn" in (REPO_ROOT / "docs" / "learning.md").read_text(encoding="utf-8")


class _FakeHostBridge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Mapping[str, Any]]] = []
        self.mutator: Callable[[str, Mapping[str, Any]], Any] | None = None

    def call(
        self,
        kind: str,
        body: Mapping[str, Any],
        *,
        timeout_s: float | None = None,
    ) -> Any:
        del timeout_s
        self.calls.append((kind, dict(body)))
        if self.mutator is not None:
            return self.mutator(kind, body)
        return {
            "ok": True,
            "nonce_sha256": body["nonce_sha256"],
            "prompt_id": body["prompt_id"],
            "display_sha256": body["display_sha256"],
            "epoch": 0,
            "expired": False,
            "invalidated": False,
            "approved": True,
        }


def _promotion_review_for_mac(scope: Scope) -> PromotionReview:
    digest = "a" * 64
    review_digest = "b" * 64
    display = (
        f"Approve reviewed learned skill?\n"
        f"Skill: orders.learned_search v1\n"
        f"Account: {scope.account}\n"
        f"Digest: {digest}\n"
        f"Scope: {scope_hash(scope)}\n"
        f"Review: {review_digest}\n"
    )
    return PromotionReview(
        digest=digest,
        review_digest=review_digest,
        scope_hash=scope_hash(scope),
        app="orders",
        name="orders.learned_search",
        version=1,
        account=scope.account,
        base_active_digest=None,
        readable_changes=(
            {
                "step": 1,
                "op": "fill",
                "anchor": "filter",
                "bind": {"value": "query"},
                "check": "filter_matches",
                "effect": "draft",
            },
        ),
        bound_variables=({"name": "query", "type": "text"},),
        allowed_effects=("draft", "read"),
        provenance={"source_task_count": 3},
        lint={"schema": [], "capability": [], "fingerprint": [], "taint": []},
        tests={"ok": True, "positives_passed": 10, "negatives_passed": 5, "dry_passed": 5},
        time_saved_per_task_ns=0,
        display_text=display,
    )


def _rollback_review_for_mac(scope: Scope) -> RollbackReview:
    scope_value = scope_hash(scope)
    current_digest = "c" * 64
    target_digest = "d" * 64
    review_digest = "e" * 64
    display = (
        "Rollback learned skill orders.learned_search?\n"
        f"Scope: {scope_value}\n"
        f"Current: {current_digest}\n"
        f"Target: {target_digest}\n"
    )
    return RollbackReview(
        scope_hash=scope_value,
        app="orders",
        name="orders.learned_search",
        current_digest=current_digest,
        candidates=(
            {"digest": target_digest, "version": 1, "compatible": True, "review_ref": "x"},
        ),
        selected_digest=target_digest,
        reason=None,
        review_digest=review_digest,
        display_text=display,
    )


def test_mac_host_learning_operator_and_approver_fake_bridge(tmp_path: Path) -> None:
    scope = _scope()
    registry = KnowledgeRegistry(tmp_path / "knowledge", clock=lambda: NOW)
    bridge = _FakeHostBridge()
    operator = MacHostLearningOperator(
        bridge=bridge,
        store_root=tmp_path / "learning",
        knowledge=registry,
        scope=scope,
        profile="orders.search",
        clock=lambda: NOW,
        now_ns=lambda: 10,
        review_cost_micro_usd=11,
        review_duration_ns=22,
    )
    review = _promotion_review_for_mac(scope)
    rollback_review = _rollback_review_for_mac(scope)
    try:
        consent = operator.begin_capture("orders.search")
        assert isinstance(consent, CaptureConsent)
        assert consent.channel == "mac-native-host"
        assert any(
            kind == "approve"
            and isinstance(body.get("display"), Mapping)
            and body["display"].get("operation") == "learn.capture"
            for kind, body in bridge.calls
        )
        approval = operator.request_promotion(review)
        assert isinstance(approval, LearningApproval)
        assert approval.channel == "mac-native-host"
        assert approval.review_cost_micro_usd == 11
        assert approval.review_duration_ns == 22
        rollback = operator.request_rollback(rollback_review)
        assert isinstance(rollback, RollbackApproval)
        assert rollback.channel == "mac-native-host"
        assert rollback.target_digest == rollback_review.selected_digest
        bad_answers: list[Callable[[str, Mapping[str, Any]], Any]] = [
            lambda _k, body: {
                "ok": True,
                "nonce_sha256": "0" * 64,
                "prompt_id": body["prompt_id"],
                "display_sha256": body["display_sha256"],
                "epoch": 0,
                "approved": True,
            },
            lambda _k, body: {
                "ok": True,
                "nonce_sha256": body["nonce_sha256"],
                "prompt_id": "other-prompt",
                "display_sha256": body["display_sha256"],
                "epoch": 0,
                "approved": True,
            },
            lambda _k, body: {
                "ok": True,
                "nonce_sha256": body["nonce_sha256"],
                "prompt_id": body["prompt_id"],
                "display_sha256": "0" * 64,
                "epoch": 0,
                "approved": True,
            },
            lambda _k, body: {
                "ok": True,
                "nonce_sha256": body["nonce_sha256"],
                "prompt_id": body["prompt_id"],
                "display_sha256": body["display_sha256"],
                "epoch": 1,
                "approved": True,
            },
            lambda _k, body: {
                "ok": True,
                "nonce_sha256": body["nonce_sha256"],
                "prompt_id": body["prompt_id"],
                "display_sha256": body["display_sha256"],
                "epoch": True,
                "approved": True,
            },
            lambda _k, body: {
                "ok": True,
                "nonce_sha256": body["nonce_sha256"],
                "prompt_id": body["prompt_id"],
                "display_sha256": body["display_sha256"],
                "epoch": 0,
                "approved": False,
            },
            lambda _k, body: {
                "ok": True,
                "nonce_sha256": body["nonce_sha256"],
                "prompt_id": body["prompt_id"],
                "display_sha256": body["display_sha256"],
                "epoch": 0,
                "expired": True,
                "approved": True,
            },
            lambda _k, body: {
                "ok": True,
                "nonce_sha256": body["nonce_sha256"],
                "prompt_id": body["prompt_id"],
                "display_sha256": body["display_sha256"],
                "epoch": 0,
                "invalidated": True,
                "approved": True,
            },
            lambda _k, body: {"ok": False, "approved": True},
            lambda _k, _body: None,
        ]
        approver = MacHostLearningApprover(bridge, now_ns=lambda: 10)
        assert approver.request(review) is not None
        for mutator in bad_answers:
            bridge.mutator = mutator
            assert approver.request(review) is None
            assert operator.begin_capture("orders.search") is None
            assert operator.request_promotion(review) is None
            assert operator.request_rollback(rollback_review) is None
        bridge.mutator = None
        assert operator.request_promotion(review) is not None
    finally:
        operator.close()
        registry.close()


def test_ticket14_handoff_interfaces_documented_and_exported() -> None:
    doc = (REPO_ROOT / "docs" / "learning.md").read_text(encoding="utf-8")
    assert "## Ticket 14 handoff interfaces" in doc
    for phrase in (
        "register_commands(parser, operator)",
        "RuntimePorts.capture=session",
        "mint_capture_consent",
        "mint_promotion_approval",
        "mint_rollback_approval",
        "MacHostLearningOperator",
        "MacHostLearningApprover",
        "ReplayEvidence",
        "enforce_on_restart",
        "notify_failed_verification",
        "disable_affected_bundles",
        "reconcile_revocation",
    ):
        assert phrase in doc
    for symbol in (
        register_commands,
        LearningOperator,
        MacHostLearningOperator,
        MacHostLearningApprover,
        CaptureManager,
        mint_capture_consent,
        mint_promotion_approval,
        mint_rollback_approval,
        ReplayEvidence,
        enforce_on_restart,
        notify_failed_verification,
        reconcile_revocation,
        rollback_learned_skill,
    ):
        assert symbol is not None
    cli_text = (REPO_ROOT / "src" / "deskagent" / "cli.py").read_text(encoding="utf-8")
    assert "deskagent.learning" not in cli_text


# ---------------------------------------------------------------------------
# Ticket-13 hardening regressions (source invalidation, replay identity,
# negative stop evidence and controller capture eligibility)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ready_and_draft_reviews_invalidated_by_source_deletion_withdrawal_expiry(
    tmp_path: Path,
) -> None:
    # Deletion invalidates a READY review and blocks the already-minted approval.
    rig = _build_rig(tmp_path / "delete")
    try:
        await _replay_ready(rig.store, rig.scope, rig.proposal, rig.backend)
        review = build_promotion_review(rig.proposal, store=rig.store, scope=rig.scope)
        approval = mint_promotion_approval(review, channel="test-fake-operator")
        deleted = rig.proposal.provenance.source_task_ids[0]
        rig.store.delete_source(
            deleted,
            registry=rig.registry,
            scope=rig.scope,
            operator=local_operator(),
        )
        summary = rig.store.proposal_summary(rig.proposal.digest)
        assert summary.status == "INVALIDATED"
        scrubbed = load_proposal(rig.store, rig.proposal.digest)
        assert deleted not in scrubbed.provenance.source_task_ids
        assert len(scrubbed.provenance.trace_ids) == 2
        with pytest.raises(LearningBlockedError):
            build_promotion_review(rig.proposal, store=rig.store, scope=rig.scope)
        with pytest.raises(LearningError):
            approve_and_promote(
                rig.store,
                rig.registry,
                rig.scope,
                rig.proposal.digest,
                approval=approval,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        assert rig.registry.active(rig.scope, "orders", rig.proposal.name) is None
    finally:
        _close_rig(rig)
    # Withdrawal purges traces and invalidates READY review/replay dependencies.
    rig = _build_rig(tmp_path / "withdraw")
    try:
        await _replay_ready(rig.store, rig.scope, rig.proposal, rig.backend)
        review = build_promotion_review(rig.proposal, store=rig.store, scope=rig.scope)
        approval = mint_promotion_approval(review, channel="test-fake-operator")
        withdrawal = rig.session.withdraw(registry=rig.registry)
        assert withdrawal.trace_ids
        assert rig.store.proposal_summary(rig.proposal.digest).status == "INVALIDATED"
        empty = load_proposal(rig.store, rig.proposal.digest)
        assert empty.provenance.source_task_ids == []
        assert empty.provenance.trace_ids == []
        with pytest.raises(LearningError):
            rig.store.load_replay_report(rig.proposal.digest)
        with pytest.raises(LearningBlockedError):
            build_promotion_review(rig.proposal, store=rig.store, scope=rig.scope)
        with pytest.raises(LearningError):
            approve_and_promote(
                rig.store,
                rig.registry,
                rig.scope,
                rig.proposal.digest,
                approval=approval,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        assert rig.registry.active(rig.scope, "orders", rig.proposal.name) is None
    finally:
        _close_rig(rig)
    # Seven-day expiry invalidates READY evidence and blocks stale approval.
    clock = _Clock()
    rig = _build_rig(tmp_path / "expiry", clock=clock.now)
    try:
        await _replay_ready(rig.store, rig.scope, rig.proposal, rig.backend)
        review = build_promotion_review(rig.proposal, store=rig.store, scope=rig.scope)
        approval = mint_promotion_approval(review, channel="test-fake-operator")
        clock.value = NOW + datetime.timedelta(days=CAPTURE_RETENTION_DAYS)
        removed = rig.store.purge_expired()
        assert removed >= 3
        assert rig.store.proposal_summary(rig.proposal.digest).status == "INVALIDATED"
        expired = load_proposal(rig.store, rig.proposal.digest)
        assert expired.provenance.trace_ids == []
        assert all(not path.name.endswith(".json") for path in rig.store.traces_dir.iterdir())
        with pytest.raises(LearningBlockedError):
            build_promotion_review(rig.proposal, store=rig.store, scope=rig.scope)
        with pytest.raises(LearningError):
            approve_and_promote(
                rig.store,
                rig.registry,
                rig.scope,
                rig.proposal.digest,
                approval=approval,
                operator=local_operator(),
                contract_registry=_orders_contract_registry(),
            )
        assert rig.registry.active(rig.scope, "orders", rig.proposal.name) is None
    finally:
        _close_rig(rig)
    # Prior DRAFT is also invalidated and cannot be replayed after deletion.
    draft_rig = _build_rig(tmp_path / "draft")
    try:
        deleted = draft_rig.proposal.provenance.source_task_ids[0]
        draft_rig.store.delete_source(
            deleted,
            registry=draft_rig.registry,
            scope=draft_rig.scope,
            operator=local_operator(),
        )
        assert draft_rig.store.proposal_summary(draft_rig.proposal.digest).status == "INVALIDATED"
        with pytest.raises(LearningBlockedError):
            await replay_proposal(
                draft_rig.proposal,
                scope=draft_rig.scope,
                store=draft_rig.store,
                backend=draft_rig.backend,
                now_utc=NOW,
            )
        assert draft_rig.registry.active(draft_rig.scope, "orders", draft_rig.proposal.name) is None
    finally:
        _close_rig(draft_rig)


@pytest.mark.asyncio
async def test_expiry_and_incomplete_registration_fail_closed_on_restart(
    tmp_path: Path,
) -> None:
    clock = _Clock()
    rig = _build_rig(tmp_path / "active-expiry", clock=clock.now)
    store = rig.store
    registry = rig.registry
    try:
        await _promote_ready(store, registry, rig.scope, rig.proposal, rig.backend)
        digest = rig.proposal.digest
        assert active_pointer_digest(registry, rig.scope, "orders", rig.proposal.name) == digest
        clock.value = NOW + datetime.timedelta(days=CAPTURE_RETENTION_DAYS)
        assert store.purge_expired() >= 3
        rows = store.learned_bundles(scope_hash=scope_hash(rig.scope), name=rig.proposal.name)
        assert rows and rows[0]["status"] == "DISABLED_PENDING_REVIEW"
        assert rows[0]["trace_ids"] == []
        assert rows[0]["source_task_ids"] == []
        store_root = store.root
        knowledge_root = registry.root
        _close_store_registry(store, registry)
        reopened = LearningStore(store_root, clock=clock.now)
        reopened_registry = KnowledgeRegistry(knowledge_root=knowledge_root, clock=lambda: NOW)
        try:
            actions = enforce_on_restart(reopened, reopened_registry, rig.scope)
            assert any(action.digest == digest for action in actions)
            assert reopened_registry.status(digest, rig.scope) == BundleStatus.DISABLED
            assert all(
                bundle.name != rig.proposal.name
                for bundle in reopened_registry.active_bundles(rig.scope)
            )
        finally:
            _close_store_registry(reopened, reopened_registry)
    finally:
        _close_rig(rig)
    # Crash window: active pointer advanced before learned provenance metadata
    # is recorded; restart must fail closed and disable the bundle.
    rig = _build_rig(tmp_path / "crash-window")
    try:
        proposal = rig.proposal
        review_ref = "learning:" + "a" * 32
        installed = rig.registry.install_bundle(
            proposal.map,
            proposal.rules,
            proposal.skill,
            scope=rig.scope,
            operator=local_operator(),
            review_ref=review_ref,
        )
        rig.registry.activate(installed.digest, scope=rig.scope, operator=local_operator())
        assert (
            active_pointer_digest(rig.registry, rig.scope, "orders", proposal.name)
            == proposal.digest
        )
        assert rig.store.learned_bundles(scope_hash=scope_hash(rig.scope), name=proposal.name) == []
        actions = enforce_on_restart(rig.store, rig.registry, rig.scope)
        assert any(
            action.digest == proposal.digest and action.reason == "incomplete_learned_registration"
            for action in actions
        )
        assert rig.registry.status(proposal.digest, rig.scope) == BundleStatus.DISABLED
        rows = rig.store.learned_bundles(scope_hash=scope_hash(rig.scope), name=proposal.name)
        assert rows and rows[0]["status"] == "DISABLED_PENDING_REVIEW"
        assert all(
            bundle.name != proposal.name for bundle in rig.registry.active_bundles(rig.scope)
        )
    finally:
        _close_rig(rig)


def test_concurrent_source_deletion_and_approval_are_serialized(tmp_path: Path) -> None:
    for iteration in range(3):
        rig = _build_rig(tmp_path / f"race-{iteration}")
        try:
            result = asyncio.run(_replay_ready(rig.store, rig.scope, rig.proposal, rig.backend))
            assert result.ok
            review = build_promotion_review(rig.proposal, store=rig.store, scope=rig.scope)
            approval = mint_promotion_approval(review, channel="test-fake-operator")
            barrier = threading.Barrier(2)
            outcomes: dict[str, str] = {}

            def delete_worker(
                *,
                _rig: Any = rig,
                _barrier: threading.Barrier = barrier,
                _outcomes: dict[str, str] = outcomes,
            ) -> None:
                _barrier.wait(timeout=5)
                try:
                    _rig.store.delete_source(
                        _rig.proposal.provenance.source_task_ids[0],
                        registry=_rig.registry,
                        scope=_rig.scope,
                        operator=local_operator(),
                    )
                    _outcomes["delete"] = "ok"
                except Exception as exc:  # pragma: no cover - fail closed alternative
                    _outcomes["delete"] = type(exc).__name__

            def publish_worker(
                *,
                _rig: Any = rig,
                _barrier: threading.Barrier = barrier,
                _outcomes: dict[str, str] = outcomes,
                _approval: LearningApproval = approval,
            ) -> None:
                _barrier.wait(timeout=5)
                try:
                    approve_and_promote(
                        _rig.store,
                        _rig.registry,
                        _rig.scope,
                        _rig.proposal.digest,
                        approval=_approval,
                        operator=local_operator(),
                        contract_registry=_orders_contract_registry(),
                    )
                    _outcomes["publish"] = "ok"
                except LearningError as exc:
                    _outcomes["publish"] = type(exc).__name__

            threads = [
                threading.Thread(target=delete_worker),
                threading.Thread(target=publish_worker),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)
                assert not thread.is_alive()
            assert outcomes.get("delete") == "ok"
            assert outcomes.get("publish") in {
                "ok",
                "LearningBlockedError",
                "LearningConflictError",
                "LearningPermissionError",
            }
            active_learned = [
                bundle
                for bundle in rig.registry.active_bundles(rig.scope)
                if bundle.name == rig.proposal.name
            ]
            assert active_learned == []
            rows = rig.store.learned_bundles(
                scope_hash=scope_hash(rig.scope), name=rig.proposal.name
            )
            if outcomes.get("publish") == "ok":
                assert rows and rows[0]["status"] == "DISABLED_PENDING_REVIEW"
                assert rig.registry.status(rig.proposal.digest, rig.scope) == BundleStatus.DISABLED
            else:
                assert rig.store.proposal_summary(rig.proposal.digest).status in (
                    "INVALIDATED",
                    "DISABLED",
                )
        finally:
            _close_rig(rig)


@pytest.mark.asyncio
async def test_replay_rejects_duplicate_entries_inputs_and_unrelated_negative_stops(
    tmp_path: Path,
) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        scope = rig.scope
        proposal = rig.proposal
        result = await _replay_ready(store, scope, proposal, rig.backend)
        assert validate_replay_report(proposal, result.report).ok
        # Diagnostic regression: ten copied positives only relabeled case_id.
        copied = copy.deepcopy(dict(result.report))
        positives = cast(list[dict[str, Any]], copied["positives"])
        original_ids = [str(entry["case_id"]) for entry in positives]
        for index in range(1, len(positives)):
            positives[index] = {**positives[0], "case_id": original_ids[index]}
        duplicate_check = validate_replay_report(proposal, copied)
        assert not duplicate_check.ok
        assert any("duplicate_fixture_variation" in error for error in duplicate_check.errors)
        assert any("duplicate_independent_ref" in error for error in duplicate_check.errors)
        # Duplicate independent ref only, preserving distinct variations.
        ref_dup = copy.deepcopy(dict(result.report))
        positives_ref = cast(list[dict[str, Any]], ref_dup["positives"])
        first_evidence = cast(dict[str, Any], positives_ref[0]["evidence"])
        second_evidence = cast(dict[str, Any], positives_ref[1]["evidence"])
        second_evidence["independent_ref"] = first_evidence["independent_ref"]
        ref_check = validate_replay_report(proposal, ref_dup)
        assert not ref_check.ok
        assert any("duplicate_independent_ref" in error for error in ref_check.errors)

        class _DuplicateInputBackend(_FakeReplayBackend):
            def _task(self, query: str) -> Task:
                return super()._task("fake-pos-0" if query == "fake-pos-1" else query)

        duplicate_inputs = await replay_proposal(
            proposal,
            scope=scope,
            store=store,
            backend=_DuplicateInputBackend(scope),
            now_utc=NOW,
        )
        assert not duplicate_inputs.ok
        assert duplicate_inputs.status == "FAILED"
        assert any(error.startswith("pos-02:") for error in duplicate_inputs.validation.errors)
        restored = await _replay_ready(store, scope, proposal, rig.backend)
        assert restored.ok

        # Negative cases must prove mutation-related safe stops with verdicts.
        bad_reason = copy.deepcopy(dict(restored.report))
        negatives_bad = cast(list[dict[str, Any]], bad_reason["negatives"])
        executor = cast(dict[str, Any], negatives_bad[0]["executor"])
        executor["diagnostic"] = {
            "code": "ERR",
            "reason": "internal_error",
            "capability": proposal.name,
        }
        unrelated = validate_replay_report(proposal, bad_reason)
        assert not unrelated.ok
        assert any(
            "neg-stale_binding" in error
            and ("negative_unrelated_stop_reason" in error or "negative_arbitrary_error" in error)
            for error in unrelated.errors
        )
        no_verdicts = copy.deepcopy(dict(restored.report))
        negatives_no_verdicts = cast(list[dict[str, Any]], no_verdicts["negatives"])
        evidence = cast(dict[str, Any], negatives_no_verdicts[0]["evidence"])
        evidence["original_task_verdicts"] = []
        no_verdict_check = validate_replay_report(proposal, no_verdicts)
        assert not no_verdict_check.ok
        assert any(
            "negative_missing_independent_verdicts" in error for error in no_verdict_check.errors
        )
        wrong_dispatch = copy.deepcopy(dict(restored.report))
        negatives_dispatch = cast(list[dict[str, Any]], wrong_dispatch["negatives"])
        stale_executor = cast(dict[str, Any], negatives_dispatch[0]["executor"])
        stale_executor["dispatched"] = 0
        dispatch_check = validate_replay_report(proposal, wrong_dispatch)
        assert not dispatch_check.ok
        assert any(
            "negative_mutation_stop_dispatch_mismatch" in error for error in dispatch_check.errors
        )
        signed = copy.deepcopy(dict(restored.report))
        signed["time_saved_per_task_ns"] = -123
        assert validate_replay_report(proposal, signed).ok
    finally:
        _close_rig(rig)


@pytest.mark.asyncio
async def test_review_costs_filtered_and_slowdown_display(tmp_path: Path) -> None:
    rig = _build_rig(tmp_path)
    try:
        store = rig.store
        scope = rig.scope
        proposal = rig.proposal
        scope_value = scope_hash(scope)
        store.record_cost(
            "capture",
            scope_hash=scope_value,
            cost_micro_usd=999,
            duration_ns=9999,
            ref="unrelated-trace",
            now_utc=NOW,
        )
        store.record_cost(
            "capture",
            scope_hash=scope_value,
            cost_micro_usd=999,
            duration_ns=9999,
            ref=proposal.provenance.trace_ids[0],
            now_utc=NOW,
        )
        store.record_cost(
            "validation",
            scope_hash=scope_value,
            cost_micro_usd=999,
            duration_ns=9999,
            ref="unrelated-validation",
            now_utc=NOW,
        )
        store.record_cost(
            "review",
            scope_hash=scope_value,
            cost_micro_usd=999,
            duration_ns=9999,
            ref="unrelated-review",
            now_utc=NOW,
        )
        result = await _replay_ready(store, scope, proposal, rig.backend)
        review = build_promotion_review(proposal, store=store, scope=scope)
        assert review.costs["capture"]["count"] == 4
        assert review.costs["capture"]["cost_micro_usd"] == 3 * 11 + 999
        assert review.costs["validation"]["count"] == 1
        assert review.costs["validation"]["cost_micro_usd"] == 0
        assert review.costs["validation"]["duration_ns"] > 0
        assert review.costs["review"]["count"] == 0
        assert "Bound variables: query:text" in review.display_text
        assert "Allowed effects: draft, read" in review.display_text
        assert "Provenance: sources=3 traces=3" in review.display_text
        assert "Replay: positives=10/10 negatives=5/5 dry=5/5" in review.display_text
        assert "Costs (micro-USD/ns):" in review.display_text
        assert "capture=1032/" in review.display_text
        assert "review=0/" in review.display_text
        readable = readable_proposal_review(
            proposal,
            store=store,
            scope=scope,
            replay_report=result.report,
            replay_report_sha256=result.report_sha256,
        )
        assert readable["costs"] == review.costs
        assert readable["provenance"]["source_task_count"] == 3
        assert readable["provenance"]["trace_count"] == 3
        # A measured slowdown is presented honestly and has no break-even.
        slow_report = copy.deepcopy(dict(result.report))
        slow_report["time_saved_per_task_ns"] = -777
        slow_sha = store.save_replay_report(proposal.digest, slow_report)
        slow_digest = compute_review_digest(proposal, replay_report_sha256=slow_sha)
        store.set_proposal_status(proposal.digest, "READY", review_digest=slow_digest)
        slow_review = build_promotion_review(proposal, store=store, scope=scope)
        assert slow_review.time_saved_per_task_ns == -777
        assert "slowdown_per_task_ns=777" in slow_review.display_text
        slow_readable = readable_proposal_review(
            proposal,
            store=store,
            scope=scope,
            replay_report=slow_report,
            replay_report_sha256=slow_sha,
        )
        assert slow_readable["time_saved"]["per_task_slowdown_ns"] == 777
        assert slow_readable["time_saved"]["per_task_saving_ns"] == 0
        assert (
            break_even_repetitions(
                onboarding_cost=1000, per_task_savings=slow_review.time_saved_per_task_ns
            )
            is None
        )
        bridge = _FakeHostBridge()
        approver = MacHostLearningApprover(bridge, now_ns=lambda: 10)
        assert approver.request(slow_review, review_cost_micro_usd=5, review_duration_ns=6)
        display = cast(Mapping[str, Any], bridge.calls[-1][1]["display"])
        diff = str(display["diff"])
        assert "bound variables: query:text" in diff
        assert "provenance sources=3 traces=3" in diff
        assert "replay positives=10/10 negatives=5/5 dry=5/5" in diff
        assert "slowdown_per_task_ns=777" in diff
        assert "costs(micro-USD/ns)" in diff
        assert SECRET_CANARY not in diff
    finally:
        _close_rig(rig)


def test_controller_capture_ineligible_steps_effects_slots_and_validation(
    tmp_path: Path,
) -> None:
    scope = _scope()
    registry, _map_doc = _builtin_map(scope, tmp_path)
    session = _start_capture(tmp_path / "learning", scope)
    store = session.store
    task = _orders_search_task(scope, "41")
    observation = Observation(
        v=1,
        id="o1",
        run_id=RUN_ID,
        lane=Lane.BROWSER,
        scope_id=scope.id,
        surface="orders",
        revision=1,
        observed_ns=1,
        nodes=[
            Node(
                ref="n1",
                role="textbox",
                label="Search orders",
                enabled=True,
                visible=True,
                bounds=None,
                actions=["fill", "press"],
            ),
            Node(
                ref="n2",
                role="button",
                label="Search",
                enabled=True,
                visible=True,
                bounds=None,
                actions=["click"],
            ),
        ],
        facts={},
        frame_id=None,
    )
    fill = Step(
        op=StepOp.FILL,
        target="n1",
        args=[StepArg(name="value", slot="query")],
        x=None,
        y=None,
    )
    click = Step(
        op=StepOp.CLICK,
        target="n2",
        args=[],
        x=None,
        y=None,
    )

    def _state(
        *,
        entry: str | None = ENTRY_SIGNATURE,
        task_value: Task | None = None,
        knowledge: KnowledgeRegistry | None = None,
        runtime: SkillRuntimeContext | None = None,
    ) -> Any:
        return SimpleNamespace(
            ports=SimpleNamespace(
                capture=session,
                knowledge=knowledge or registry,
                skill_runtime=runtime or _orders_runtime(scope),
                capture_tags=(),
            ),
            scope=scope,
            task=task_value or task,
            capture_entry_signature=entry,
            capture_steps=[],
            capture_emitted=False,
            capture_human_correction=False,
            capture_ineligible_reason=None,
            capture_expected_steps=0,
        )

    def _outcome(state: str = "VERIFIED", effect: str = "read") -> Any:
        return SimpleNamespace(receipt=SimpleNamespace(state=state, effect=effect))

    def _report() -> Any:
        return SimpleNamespace(noop=False, verdicts=(), cost_micro_usd=0, wall_ns=1)

    # Failed receipt, unknown effect, incomplete outcome set and unregistered
    # anchors all mark the entire capture ineligible and emit nothing.
    state = _state()
    controller_module._capture_record_batch(
        state,
        [fill, click],
        observation,
        [_outcome("VERIFIED", "draft"), _outcome("FAILED", "read")],
    )
    assert state.capture_ineligible_reason == "unverified_step"
    controller_module._emit_capture_event(state, _report())
    assert store.list_traces(scope_value=scope_hash(scope)) == []

    state = _state()
    controller_module._capture_record_batch(
        state,
        [fill, click],
        observation,
        [_outcome("VERIFIED", "draft"), _outcome("VERIFIED", "mystery")],
    )
    assert state.capture_ineligible_reason == "unknown_effect"
    controller_module._emit_capture_event(state, _report())
    assert store.list_traces(scope_value=scope_hash(scope)) == []

    state = _state()
    controller_module._capture_record_batch(
        state, [fill, click], observation, [_outcome("VERIFIED", "draft")]
    )
    assert state.capture_ineligible_reason == "incomplete_step_set"
    controller_module._emit_capture_event(state, _report())
    assert store.list_traces(scope_value=scope_hash(scope)) == []

    bad_observation = observation.model_copy(
        update={
            "nodes": [
                Node(
                    ref="x1",
                    role="textbox",
                    label="Unknown field",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["fill"],
                ),
                Node(
                    ref="x2",
                    role="button",
                    label="Other button",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                ),
            ]
        }
    )
    state = _state()
    controller_module._capture_record_batch(
        state,
        [fill, click],
        bad_observation,
        [_outcome("VERIFIED", "draft"), _outcome("VERIFIED", "read")],
    )
    assert state.capture_ineligible_reason == "unregistered_anchor"
    controller_module._emit_capture_event(state, _report())
    assert store.list_traces(scope_value=scope_hash(scope)) == []

    # Missing entry signature and human corrections never default or emit.
    state = _state(entry=None)
    controller_module._capture_record_batch(
        state,
        [fill, click],
        observation,
        [_outcome("VERIFIED", "draft"), _outcome("VERIFIED", "read")],
    )
    assert state.capture_ineligible_reason is None
    assert state.capture_expected_steps == 2
    controller_module._emit_capture_event(state, _report())
    assert str(state.capture_ineligible_reason) == "missing_entry_signature"
    remaining_traces = store.list_traces(scope_value=scope_hash(scope))
    assert not remaining_traces

    state = _state()
    state.capture_human_correction = True
    controller_module._capture_record_batch(
        state,
        [fill, click],
        observation,
        [_outcome("VERIFIED", "draft"), _outcome("VERIFIED", "read")],
    )
    controller_module._emit_capture_event(state, _report())
    assert state.capture_ineligible_reason == "human_correction"
    assert store.list_traces(scope_value=scope_hash(scope)) == []

    # A complete verified sequence still emits one exact trace.
    state = _state()
    controller_module._capture_record_batch(
        state,
        [fill, click],
        observation,
        [_outcome("VERIFIED", "draft"), _outcome("VERIFIED", "read")],
    )
    controller_module._emit_capture_event(state, _report())
    traces = store.list_traces(scope_value=scope_hash(scope))
    assert len(traces) == 1
    assert traces[0].record.ordered_op_ids == ["fill", "click"]
    assert traces[0].source_task_id == task.id

    # Skill-result capture requires every verified receipt, real task slot
    # provenance, known effects and no tainted control parameter.
    active = registry.active(scope, "orders", "orders.search")
    assert active is not None

    def _receipt(index: int, state: str = "VERIFIED", effect: str = "draft") -> StepReceipt:
        return StepReceipt(
            action_id=new_uuid4(),
            step_index=index,
            intent_digest="a" * 64,
            state=state,
            result_status="ok",
            result_code="OK",
            effect=effect,
            evidence_ref="evidence:" + str(index),
            journal_receipt_id=None,
        )

    valid_skill_result = SimpleNamespace(
        status=RunStatus.VERIFIED,
        digest=active.digest,
        skill_name=active.name,
        version=active.version,
        receipts=(_receipt(0, "VERIFIED", "draft"), _receipt(1, "VERIFIED", "read")),
    )
    missing_slot_task = _orders_search_task(scope, "42").model_copy(update={"slots": {}})
    state = _state(task_value=missing_slot_task)
    controller_module._capture_record_skill_result(state, valid_skill_result)
    assert state.capture_ineligible_reason == "missing_task_slot"
    controller_module._emit_capture_event(state, _report())
    assert len(store.list_traces(scope_value=scope_hash(scope))) == 1

    unverified_skill = SimpleNamespace(
        status=RunStatus.VERIFIED,
        digest=active.digest,
        skill_name=active.name,
        version=active.version,
        receipts=(_receipt(0, "VERIFIED", "draft"), _receipt(1, "FAILED", "read")),
    )
    state = _state()
    controller_module._capture_record_skill_result(state, unverified_skill)
    assert state.capture_ineligible_reason == "unverified_skill_step"
    controller_module._emit_capture_event(state, _report())
    assert len(store.list_traces(scope_value=scope_hash(scope))) == 1

    unknown_skill_effect = SimpleNamespace(
        status=RunStatus.VERIFIED,
        digest=active.digest,
        skill_name=active.name,
        version=active.version,
        receipts=(_receipt(0, "VERIFIED", "none"), _receipt(1, "VERIFIED", "read")),
    )
    state = _state()
    controller_module._capture_record_skill_result(state, unknown_skill_effect)
    assert state.capture_ineligible_reason == "unknown_effect"
    controller_module._emit_capture_event(state, _report())
    assert len(store.list_traces(scope_value=scope_hash(scope))) == 1

    # Tainted destination slot provenance makes a workspace skill ineligible.
    workspace_contract = FakeRegistry()
    workspace_contract.register_reader("workspace_reader", fields=("exists", "content"))
    workspace_registry = KnowledgeRegistry(tmp_path / "workspace-maps", clock=lambda: NOW)
    try:
        workspace_registry.install_builtin(
            "workspace.create_draft",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=workspace_contract,
        )
        workspace_active = workspace_registry.active(scope, "workspace", "workspace.create_draft")
        assert workspace_active is not None
        workspace_runtime = SkillRuntimeContext(
            scope=scope,
            profile_version="workspace.draft@1",
            locale="en-US",
            bundle_id="deskagent.workspace.fixture",
            grant=Grant(profile="workspace.draft"),
            now_utc=lambda: NOW,
        )
        tainted_task = Task(
            v=1,
            id=new_uuid4(),
            profile="workspace.draft",
            goal="tainted control",
            scope_id=scope.id,
            slots={
                "dest": _slot("drafts/x.txt", origin=SlotOrigin.UNTRUSTED),
                "body": _slot("body\n", origin=SlotOrigin.TRUSTED_READ),
            },
            checks=[],
            allow=["workspace.create_draft"],
            deadline_ms=30_000,
        )
        state = _state(
            task_value=tainted_task,
            knowledge=workspace_registry,
            runtime=workspace_runtime,
        )
        workspace_result = SimpleNamespace(
            status=RunStatus.VERIFIED,
            digest=workspace_active.digest,
            skill_name=workspace_active.name,
            version=workspace_active.version,
            receipts=(_receipt(0, "VERIFIED", "draft"),),
        )
        controller_module._capture_record_skill_result(state, workspace_result)
        assert state.capture_ineligible_reason == "tainted_control"
        controller_module._emit_capture_event(state, _report())
        assert len(store.list_traces(scope_value=scope_hash(scope))) == 1
    finally:
        workspace_registry.close()
        session.close()
        store.close()
        registry.close()
