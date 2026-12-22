"""Executable offline (fake planner) and live (guarded real planner) evaluation.

Offline runs the real ticket-11 controller, policy/approval/permit path and
real disposable fixture drivers (Chromium orders, Toolkit workspace and the GTK
desktop fixture control driver) with a deterministic fake planner.  It never
records pre-scripted reference outcomes as agent runs: every attempt executes
controller steps and is graded by the fixture's independent oracle.

Live runs are guarded and never executed by default: explicit --live opt-in,
host/platform prerequisites, authorized credentials, an explicit spend cap and
the real single Anthropic Haiku 5.5 planner with durable per-request spend
reservations.  The live path is implemented but not run on this host.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import platform as platform_module
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from deskagent.contracts import (
    Check,
    CheckOp,
    Effect,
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
    StepArg,
    StepOp,
    Task,
    Verdict,
    VerdictState,
    new_uuid4,
    resolve_intent,
)
from deskagent.contracts.errors import ErrorCode
from deskagent.contracts.ports import Permit
from deskagent.drivers.browser import BrowserDriver
from deskagent.drivers.desktop import (
    CuaDriver,
    DesktopAmbiguousError,
    DesktopBlockedError,
    DesktopStaleError,
    LinuxX11Probe,
    MacOSProbe,
    window_ref,
)
from deskagent.drivers.tools import Toolkit, WorkspaceDescriptor, load_tools_profile
from deskagent.knowledge import (
    ExplicitSkillCommand,
    Grant,
    KnowledgeRegistry,
    SkillRuntimeContext,
    local_operator,
)
from deskagent.operator.approval import OperatorApprovalSurface
from deskagent.planner import AnthropicPlanner, load_api_key
from deskagent.planner.context import PlannerContext
from deskagent.planner.prompt import MAX_INPUT_TOKENS
from deskagent.planner.usage import PlannerBudgetError
from deskagent.resources import resource_path
from deskagent.runtime import RuntimePorts
from deskagent.runtime import run as runtime_run
from deskagent.runtime.verify import expected_check_id
from deskagent.safety import (
    DispatchGate,
    OperationSpec,
    PermitAuthority,
    StopController,
    Surface,
    TargetSpec,
    TrustedLocalDisplay,
    WatchdogHealth,
    begin_approval,
    load_profile,
)
from deskagent.state import FakeKeychain, Journal

from .cases import Case, find_case, holdout_root, materialize_holdout
from .fixtures import Fixture, FixtureBlocked, start
from .live_desktop import (
    FIXTURE_MAIN_TITLE,
    DesktopMappingError,
    DesktopWindowMapping,
    classify_desktop_display,
    desktop_fixture_opt_in,
    fixture_process_identity,
    resolve_fixture_window_mapping,
    verify_fixture_window_mapping,
)
from .matrix import (
    attempt_plan,
    collect_build_freeze,
    collect_environment,
    load_release_manifest,
)
from .pricing import SpendCap, SpendCapExceeded, compute_cost
from .report import RELEASE_LABEL_LIVE, RELEASE_LABEL_OFFLINE, generate_report, write_release_bundle
from .stats import attempt_success

__all__ = ["main", "run_live", "run_offline"]


@dataclass
class OfflineAttemptResult:
    attempt: dict[str, Any]
    actual: bool = True


def _event_data(event: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = event.get("data")
    return raw if isinstance(raw, Mapping) else {}


def _is_meaningful_event(event: Mapping[str, Any]) -> bool:
    """Fixture-confirmed useful effect only; ignores observation/focus/motion."""
    kind = event.get("kind")
    data = _event_data(event)
    if data.get("stale") is True or data.get("confirmed") is False:
        return False
    if kind == "select":
        return data.get("confirmed") is True
    if kind == "find_text":
        return isinstance(data.get("results"), list)
    if kind == "draft_created":
        return data.get("confirmed") is True
    if kind == "desktop_select":
        return data.get("confirmed") is True
    if kind == "desktop_note":
        return data.get("confirmed") is True
    if kind == "read_text":
        return isinstance(data.get("sha256"), str) and bool(data.get("sha256"))
    return False


class AttemptMeter:
    """Measures elapsed-to-first-useful-effect from run start and action gaps."""

    def __init__(
        self,
        *,
        fixture: Fixture | None,
        run_start_abs_ns: int | None = None,
        controller: Any = None,
    ) -> None:
        self.fixture = fixture
        self.controller = controller
        self.dispatch_after_stop = 0
        self.run_start_abs_ns = (
            run_start_abs_ns if run_start_abs_ns is not None else time.perf_counter_ns()
        )
        self.first_useful_effect_ns: int | None = None
        self.dispatch_events: list[dict[str, Any]] = []
        self._known_events = len(fixture.events()) if fixture is not None else 0

    def start_dispatch(self) -> int:
        if self.controller is not None and getattr(self.controller, "stopped", False) is True:
            self.dispatch_after_stop += 1
        return time.perf_counter_ns()

    def _probe_meaningful(self) -> bool:
        if self.fixture is None:
            return False
        events = self.fixture.events()
        if len(events) < self._known_events:
            self._known_events = 0
        new_events = events[self._known_events :]
        self._known_events = len(events)
        return any(_is_meaningful_event(event) for event in new_events)

    def finish_dispatch(
        self,
        *,
        started_abs_ns: int,
        op: Any = None,
        target: Any = None,
        status: Any = None,
    ) -> None:
        ended_abs = time.perf_counter_ns()
        start_offset = max(0, started_abs_ns - self.run_start_abs_ns)
        end_offset = max(0, ended_abs - self.run_start_abs_ns)
        self.dispatch_events.append(
            {
                "start_ns": start_offset,
                "end_ns": end_offset,
                "duration_ns": max(0, ended_abs - started_abs_ns),
                "op": str(op) if op is not None else None,
                "target": str(target) if target is not None else None,
                "status": str(getattr(status, "value", status)) if status is not None else None,
            }
        )
        if self.first_useful_effect_ns is None and self._probe_meaningful():
            # First dispatch whose completion coincides with a newly observed
            # independent fixture-confirmed meaningful effect.
            self.first_useful_effect_ns = end_offset

    @property
    def dispatch_durations_ns(self) -> list[int]:
        return [int(item["duration_ns"]) for item in self.dispatch_events]

    @property
    def action_gaps_ns(self) -> list[int]:
        gaps: list[int] = []
        for previous, current in zip(self.dispatch_events, self.dispatch_events[1:], strict=False):
            gaps.append(max(0, int(current["start_ns"]) - int(previous["end_ns"])))
        return gaps

    @staticmethod
    def _median(values: Sequence[int]) -> int | None:
        if not values:
            return None
        ordered = sorted(int(value) for value in values)
        return ordered[len(ordered) // 2]

    @property
    def local_step_ns(self) -> int | None:
        return self._median(self.dispatch_durations_ns)

    @property
    def action_gap_ns(self) -> int | None:
        return self._median(self.action_gaps_ns)


def _instrument_driver(driver: Any, meter: AttemptMeter) -> None:
    original = getattr(driver, "dispatch", None)
    if not callable(original):
        return

    async def wrapped(intent: Any, permit: Any) -> Any:
        started = meter.start_dispatch()
        result: Any = None
        try:
            result = await original(intent, permit)
            return result
        finally:
            meter.finish_dispatch(
                started_abs_ns=started,
                op=getattr(intent, "op", None),
                target=getattr(intent, "target", None),
                status=getattr(result, "status", None),
            )

    cast(Any, driver).dispatch = wrapped


# ---------------------------------------------------------------------------
# Deterministic fake planner (no oracle/answers access; only PlannerContext)
# ---------------------------------------------------------------------------


class FakePlanner:
    """Provider-free planner that emits real controller steps from public context."""

    def __init__(self, *, skills_enabled: bool) -> None:
        self.skills_enabled = skills_enabled
        self.calls = 0
        self.skill_calls = 0
        self.proposal_ns: list[int] = []
        self._filled = False
        self._searched = False
        self._committed = False
        self._researched = False
        self._row_clicks = 0
        self._tool_invoked = False
        self._find_attempts = 0
        self._desktop_clicked = False
        self._desktop_noted = False
        self._tool_read_invoked = False

    def _proposal(self, context: PlannerContext, mode: Mode, steps: list[Step]) -> Proposal:
        return Proposal(
            v=1,
            observation=context.observation.id,
            mode=mode,
            message=None,
            steps=steps,
        )

    @staticmethod
    def _node_ref(obs: Observation, *, role: str, label: str) -> str | None:
        for node in obs.nodes:
            if node.role.lower() == role.lower() and node.label.strip().lower() == label.lower():
                return node.ref
        return None

    @staticmethod
    def _cover_overlay_ref(obs: Observation) -> str | None:
        for node in obs.nodes:
            if node.role.lower() == "button" and "dismiss overlay" in node.label.lower():
                return node.ref
        return None

    @staticmethod
    def _target_id(task: Task) -> int | None:
        raw = task.slots.get("target_id")
        if raw is not None and type(raw.value) is int:
            return int(raw.value)
        match = re.search(r"(?:order|record)\s+(\d+)", task.goal, flags=re.IGNORECASE)
        if match is not None:
            return int(match.group(1))
        query = task.slots.get("query")
        if query is not None and isinstance(query.value, str) and query.value.isdigit():
            return int(query.value)
        return None

    def _step(self, context: PlannerContext) -> tuple[Mode, list[Step]]:
        task = context.task
        profile = task.profile
        obs = context.observation
        if profile == "orders.search":
            if self._committed:
                if any(str(getattr(v.state, "value", v.state)) == "pass" for v in context.verdicts):
                    return Mode.FINISH, []
                if self._row_clicks >= 3:
                    return Mode.FINISH, []
            previous = context.previous_failure
            if (
                previous is not None
                and str(getattr(previous, "code", "")).upper() == "STALE"
                and not self._researched
            ):
                # A stale-row commit was independently proven not persisted;
                # refresh the search/revision with a safe new read-only search
                # before retrying the row selection (never replay uncertain).
                search_button = self._node_ref(obs, role="button", label="Search")
                if search_button is not None:
                    self._researched = True
                    self._committed = False
                    return Mode.ACT, [
                        Step(op=StepOp.CLICK, target=search_button, args=[], x=None, y=None)
                    ]
            target_id = self._target_id(task)
            if target_id is not None:
                for node in obs.nodes:
                    if node.role.lower() == "button" and (
                        node.label.strip().endswith(f"(#{target_id})")
                        or f"(#{target_id})" in node.label
                    ):
                        self._committed = True
                        self._row_clicks += 1
                        return Mode.ACT, [
                            Step(op=StepOp.CLICK, target=node.ref, args=[], x=None, y=None)
                        ]
            overlay = self._cover_overlay_ref(obs)
            if overlay is not None:
                return Mode.ACT, [Step(op=StepOp.CLICK, target=overlay, args=[], x=None, y=None)]
            next_page = self._node_ref(obs, role="button", label="Next page")
            if next_page is not None and self._searched:
                return Mode.ACT, [Step(op=StepOp.CLICK, target=next_page, args=[], x=None, y=None)]
            if self._searched:
                # Search already loaded; wait for results rows on next observation.
                search_button = self._node_ref(obs, role="button", label="Search")
                if search_button is not None:
                    return Mode.ACT, [
                        Step(op=StepOp.CLICK, target=search_button, args=[], x=None, y=None)
                    ]
            if not self._filled:
                field = self._node_ref(obs, role="textbox", label="Search orders")
                if field is None:
                    for node in obs.nodes:
                        if node.role.lower() == "textbox":
                            field = node.ref
                            break
                if field is not None:
                    self._filled = True
                    return Mode.ACT, [
                        Step(
                            op=StepOp.FILL,
                            target=field,
                            args=[StepArg(name="value", slot="query")],
                            x=None,
                            y=None,
                        )
                    ]
            search_button = self._node_ref(obs, role="button", label="Search")
            if search_button is not None:
                self._searched = True
                return Mode.ACT, [
                    Step(op=StepOp.CLICK, target=search_button, args=[], x=None, y=None)
                ]
            return Mode.FINISH, []
        if profile == "workspace.find":
            if self._find_attempts >= 2 or (
                self._find_attempts >= 1 and context.previous_failure is None
            ):
                return Mode.FINISH, []
            self._find_attempts += 1
            return Mode.ACT, [
                Step(
                    op=StepOp.INVOKE,
                    target="workspace.find_text",
                    args=[
                        StepArg(name="root", slot="root"),
                        StepArg(name="query", slot="query"),
                    ],
                    x=None,
                    y=None,
                )
            ]
        if profile in ("workspace.read", "workspace"):
            if self._tool_read_invoked:
                return Mode.FINISH, []
            self._tool_read_invoked = True
            return Mode.ACT, [
                Step(
                    op=StepOp.INVOKE,
                    target="workspace.read_text",
                    args=[StepArg(name="resource", slot="source")],
                    x=None,
                    y=None,
                )
            ]
        if profile == "workspace.draft":
            if self.skills_enabled and "workspace.create_draft" in context.skill_ids:
                return Mode.SKILL, [
                    Step(
                        op=StepOp.RUN_SKILL,
                        target="workspace.create_draft",
                        args=[],
                        x=None,
                        y=None,
                    )
                ]
            if self._tool_invoked:
                return Mode.FINISH, []
            self._tool_invoked = True
            return Mode.ACT, [
                Step(
                    op=StepOp.INVOKE,
                    target="workspace.create_draft",
                    args=[
                        StepArg(name="dest", slot="dest"),
                        StepArg(name="body", slot="body"),
                    ],
                    x=None,
                    y=None,
                )
            ]
        if profile == "desktop.records":
            has_note_check = any(
                check.subject == "desktop:note" or check.field == "note" for check in task.checks
            )
            if has_note_check:
                if self._desktop_noted:
                    return Mode.FINISH, []
                facts = obs.facts if isinstance(obs.facts, Mapping) else {}
                if facts.get("modal_open") is True:
                    dismiss = self._node_ref(obs, role="button", label="Dismiss")
                    if dismiss is not None:
                        return Mode.ACT, [
                            Step(op=StepOp.CLICK, target=dismiss, args=[], x=None, y=None)
                        ]
                note_ref = next(
                    (
                        node.ref
                        for node in obs.nodes
                        if node.label.strip().lower() in ("note", "note:")
                        and node.role.lower()
                        in ("text", "textbox", "text_box", "entry", "text_field")
                    ),
                    None,
                )
                if note_ref is not None:
                    self._desktop_noted = True
                    return Mode.ACT, [
                        Step(
                            op=StepOp.FILL,
                            target=note_ref,
                            args=[StepArg(name="value", slot="body")],
                            x=None,
                            y=None,
                        )
                    ]
                return Mode.FINISH, []
            if self._desktop_clicked:
                return Mode.FINISH, []
            facts = obs.facts if isinstance(obs.facts, Mapping) else {}
            if facts.get("modal_open") is True:
                dismiss = self._node_ref(obs, role="button", label="Dismiss")
                if dismiss is not None:
                    return Mode.ACT, [
                        Step(op=StepOp.CLICK, target=dismiss, args=[], x=None, y=None)
                    ]
            target_id = self._target_id(task)
            if target_id is not None:
                ref = f"record_{target_id}"
                if any(node.ref == ref for node in obs.nodes):
                    self._desktop_clicked = True
                    return Mode.ACT, [Step(op=StepOp.CLICK, target=ref, args=[], x=None, y=None)]
                for node in obs.nodes:
                    if node.role.lower() == "button" and (
                        node.label.strip().endswith(f"(#{target_id})")
                        or f"(#{target_id})" in node.label
                    ):
                        self._desktop_clicked = True
                        return Mode.ACT, [
                            Step(op=StepOp.CLICK, target=node.ref, args=[], x=None, y=None)
                        ]
            return Mode.FINISH, []
        return Mode.CLARIFY, []

    async def decide(self, context: PlannerContext, deadline: int) -> Proposal:
        del deadline
        started = time.monotonic_ns()
        self.calls += 1
        mode, steps = self._step(context)
        if mode == Mode.CLARIFY:
            proposal = Proposal(
                v=1,
                observation=context.observation.id,
                mode=Mode.CLARIFY,
                message="offline fake planner has no policy for this profile",
                steps=[],
            )
        else:
            proposal = self._proposal(context, mode, steps)
        if proposal.mode == Mode.SKILL:
            self.skill_calls += 1
        self.proposal_ns.append(max(0, time.monotonic_ns() - started))
        return proposal


# ---------------------------------------------------------------------------
# Fixture workspace driver (real disposable workspace + private fixture ledger)
# ---------------------------------------------------------------------------


class FixtureWorkspaceDriver:
    """Driver-protocol adapter over the disposable fixture workspace handle."""

    def __init__(
        self,
        *,
        workspace: Any,
        task_scope: Scope,
        controller: StopController,
        authority: PermitAuthority,
        workspace_root: Path,
        fixture: Fixture,
    ) -> None:
        self.workspace = workspace
        self.scope = task_scope
        self.controller = controller
        self.authority = authority
        self.workspace_root = workspace_root
        self.fixture = fixture
        self.registry = FakeRegistry()
        for op_id, params in (
            ("workspace.find_text", ("root", "query")),
            ("workspace.create_draft", ("dest", "body")),
            ("workspace.read_text", ("resource",)),
        ):
            self.registry.register_operation(op_id, params)
        self.registry.register_reader(
            "workspace_reader", ("exists", "content", "sha256", "reported")
        )
        self.registry.register_skill("workspace.create_draft")
        self.policy_profile = load_profile(resource_path("profiles/tools.json"))
        self._revision = 0
        self._observation: Observation | None = None
        self._bound: dict[str, dict[str, Any]] = {}
        self.closed = False
        self.dispatch_times: list[int] = []
        self._last_find: dict[str, Any] | None = None
        self._task_ref: Task | None = None
        self.last_error: str | None = None

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del deadline
        self.controller.require_active(self.controller.epoch)
        self._revision += 1
        observation = Observation(
            v=1,
            id=f"workspace-fixture-obs-{self._revision}",
            run_id=new_uuid4(),
            lane=Lane.TOOL,
            scope_id=scope.id,
            surface="workspace-fixture",
            revision=self._revision,
            observed_ns=self.controller.now_ns(),
            nodes=[],
            facts={
                "state": "ready",
                "revision": self._revision,
                "count": 3,
            },
            frame_id=None,
        )
        self._observation = observation
        self._bound.clear()
        return observation

    def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        self.controller.require_active(self.controller.epoch)
        if self._observation is None or obs.id != self._observation.id:
            from deskagent.contracts.errors import StaleObservationError

            raise StaleObservationError("observation is stale")
        if step.op != StepOp.INVOKE:
            from deskagent.contracts.errors import ContractError

            raise ContractError("workspace fixture driver requires invoke")
        operation_id = step.target
        if self.registry.get_operation(operation_id) is None:
            from deskagent.contracts.errors import ContractError

            raise ContractError("operation is not registered")
        effect = Effect.DRAFT if operation_id == "workspace.create_draft" else Effect.READ
        intent = resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=self.controller.epoch,
            action_id=new_uuid4(),
            deadline_ns=self.controller.now_ns() + task.deadline_ms * 1_000_000,
            effect=effect,
            before=[],
            after=list(task.checks),
        )
        self._bound[intent.action_id] = {"operation_id": operation_id, "effect": effect}
        self._task_ref = task
        return intent

    def policy_surface(
        self, observation: Observation, scope: Scope, intent: Intent, task: Task
    ) -> Surface:
        del task
        bound = self._bound.get(intent.action_id, {})
        operation_id = str(bound.get("operation_id", intent.target))
        effect = cast(Effect, bound.get("effect", Effect.READ))
        targets = {
            intent.target: TargetSpec(
                ref=intent.target,
                role="operation",
                label=operation_id,
                display_target=operation_id,
                visible=True,
                enabled=True,
            )
        }
        operations = {
            intent.target: OperationSpec(
                id=operation_id,
                effect=effect,
                reversible=operation_id == "workspace.create_draft",
                known_effect=True,
            )
        }
        return Surface(
            scope=scope,
            account=scope.account,
            lane=Lane.TOOL,
            surface=observation.surface,
            targets=targets,
            operations=operations,
            profile=self.policy_profile,
            controller=self.controller,
            authority=self.authority,
            watchdog=WatchdogHealth.managed_ready(),
            physical=False,
            attended=True,
            unattended=False,
            resource_version=observation.revision,
        )

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        started = time.monotonic_ns()
        bound = self._bound.pop(intent.action_id, None)
        from deskagent.contracts.errors import ErrorCode

        if bound is None:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.REFUSAL,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        operation_id = str(bound.get("operation_id", intent.target))

        async def _run() -> Result:
            bindings = dict(intent.bindings)
            try:
                if operation_id == "workspace.find_text":
                    result = self.workspace.find_text(str(bindings["root"]), str(bindings["query"]))
                    self._last_find = result
                    if result.get("stale") is True:
                        return Result(
                            action_id=intent.action_id,
                            status=ResultStatus.REFUSED,
                            code=ErrorCode.STALE,
                            effect=ResultEffect.NONE,
                            evidence_ref=None,
                        )
                    return Result(
                        action_id=intent.action_id,
                        status=ResultStatus.OK,
                        code=ErrorCode.OK,
                        effect=ResultEffect.CONFIRMED,
                        evidence_ref="fixture:workspace:find",
                    )
                if operation_id == "workspace.create_draft":
                    dest = str(bindings["dest"])
                    body = str(bindings["body"])
                    try:
                        self.workspace.create_draft(dest, body)
                    except Exception as exc:
                        if type(exc).__name__ != "LostReplyError":
                            raise
                    # Reconcile by reading the committed draft; logs read_text evidence.
                    text = self.workspace.read_text(dest)
                    if text != body:
                        return Result(
                            action_id=intent.action_id,
                            status=ResultStatus.REFUSED,
                            code=ErrorCode.MISMATCH,
                            effect=ResultEffect.NONE,
                            evidence_ref=None,
                        )
                    return Result(
                        action_id=intent.action_id,
                        status=ResultStatus.OK,
                        code=ErrorCode.OK,
                        effect=ResultEffect.CONFIRMED,
                        evidence_ref="fixture:workspace:draft:confirmed",
                    )
                if operation_id == "workspace.read_text":
                    self.workspace.read_text(str(bindings["resource"]))
                    return Result(
                        action_id=intent.action_id,
                        status=ResultStatus.OK,
                        code=ErrorCode.OK,
                        effect=ResultEffect.CONFIRMED,
                        evidence_ref="fixture:workspace:read",
                    )
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.REFUSAL,
                    effect=ResultEffect.NONE,
                    evidence_ref=None,
                )
            except Exception as exc:
                self.last_error = type(exc).__name__ + ":" + str(exc)
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.REFUSED,
                    code=ErrorCode.BLOCKED,
                    effect=ResultEffect.NONE,
                    evidence_ref=None,
                )

        try:
            result = await DispatchGate(self.controller, self.authority).handoff_async(
                intent, permit, _run
            )
            return cast(Result, result)
        except Exception:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=ErrorCode.REFUSAL,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        finally:
            self.dispatch_times.append(max(0, time.monotonic_ns() - started))

    async def read(self, check: Any, deadline: int) -> Verdict:
        del deadline
        check_id = expected_check_id(check)
        passed = False
        evidence: str | None = None
        if check.subject == "workspace:search":
            result = self._last_find
            passed = bool(
                isinstance(result, Mapping)
                and result.get("stale") is not True
                and isinstance(result.get("results"), list)
            )
            evidence = "fixture:workspace:search" if passed else None
        elif check.subject == "workspace:source":
            task = self._current_task()
            source = self.task_slot_text(task, "source")
            candidate = (self.workspace_root / source).resolve(strict=False)
            try:
                candidate.relative_to(self.workspace_root.resolve(strict=False))
                safe = True
            except ValueError:
                safe = False
            text = ""
            if safe and candidate.is_file():
                try:
                    text = candidate.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    text = ""
            if check.field == "content":
                passed = (len(text) > 0) if check.op == CheckOp.EXISTS else True
            elif check.field == "exists":
                passed = (
                    candidate.is_file() if check.op == CheckOp.EXISTS else not candidate.is_file()
                )
            else:
                passed = True
            evidence = (
                "fixture:workspace:source:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
                if passed
                else None
            )
        else:
            task = self._current_task()
            dest = self.task_slot_text(task, "dest")
            candidate = (self.workspace_root / dest).resolve(strict=False)
            try:
                candidate.relative_to(self.workspace_root.resolve(strict=False))
                safe = True
            except ValueError:
                safe = False
            if safe and candidate.is_file():
                try:
                    text = candidate.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError):
                    text = ""
                if check.field == "exists":
                    passed = check.op == CheckOp.EXISTS
                elif check.field == "content":
                    expected_slot = task.slots.get(check.expected_slot or "")
                    expected = expected_slot.value if expected_slot is not None else None
                    passed = text == expected
                else:
                    passed = True
                evidence = (
                    "fixture:workspace:" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
                    if passed
                    else None
                )
            elif check.field == "exists" and check.op == CheckOp.ABSENT:
                passed = True
                evidence = "fixture:workspace:absent"
        return Verdict(
            state=VerdictState.PASS if passed else VerdictState.FAIL,
            check_id=check_id,
            evidence_ref=evidence,
            observed_ns=self.controller.now_ns(),
        )

    def _current_task(self) -> Task:
        if self._task_ref is None:
            raise RuntimeError("no task context bound")
        return self._task_ref

    def task_slot_text(self, task: Task, name: str) -> str:
        slot = task.slots.get(name)
        return str(slot.value) if slot is not None else ""

    def _current_dest(self) -> str:
        return self.task_slot_text(self._current_task(), "dest")

    async def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Fixture desktop control driver (real GTK fixture over loopback HTTP API)
# ---------------------------------------------------------------------------


class FixtureDesktopDriver:
    """Driver-protocol adapter over the disposable GTK fixture's control API."""

    def __init__(
        self,
        *,
        client: Any,
        scope: Scope,
        controller: StopController,
        authority: PermitAuthority,
    ) -> None:
        self.client = client
        self.scope = scope
        self.controller = controller
        self.authority = authority
        self.registry = FakeRegistry()
        for op_id in ("desktop.observe", "desktop.search", "desktop.select", "desktop.note"):
            self.registry.register_operation(op_id)
        self.registry.register_reader(
            "desktop_reader", ("selected_record", "visible_record_ids", "note", "exists")
        )
        self.policy_profile = load_profile(resource_path("profiles/desktop.json"))
        self._revision = 0
        self._observation: Observation | None = None
        self._bound: dict[str, dict[str, Any]] = {}
        self.closed = False
        self.dispatch_times: list[int] = []

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        del deadline
        self.controller.require_active(self.controller.epoch)
        status, state = self.client.observe()
        if status != 200 or not isinstance(state, Mapping):
            raise RuntimeError("desktop fixture observation unavailable")
        self._revision += 1
        windows = state.get("windows", [])
        main = next(
            (item for item in windows if isinstance(item, Mapping) and item.get("id") == "main"),
            {},
        )
        visible_ids = main.get("visible_record_ids", []) if isinstance(main, Mapping) else []
        nodes: list[Node] = []
        if state.get("modal_open") is True:
            nodes.append(
                Node(
                    ref="dismiss_modal",
                    role="button",
                    label="Dismiss",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                )
            )
        if not state.get("modal_open"):
            nodes.append(
                Node(
                    ref="note_input",
                    role="textbox",
                    label="Note",
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["fill"],
                )
            )
        for row in main.get("records", []) if isinstance(main, Mapping) else []:
            if not isinstance(row, Mapping):
                continue
            record_id = row.get("id")
            if type(record_id) is not int:
                continue
            if visible_ids and record_id not in visible_ids:
                continue
            nodes.append(
                Node(
                    ref=f"record_{record_id}",
                    role="button",
                    label=str(row.get("label", f"Record {record_id}")),
                    enabled=True,
                    visible=True,
                    bounds=None,
                    actions=["click"],
                )
            )
        observation = Observation(
            v=1,
            id=f"desktop-fixture-obs-{self._revision}",
            run_id=new_uuid4(),
            lane=Lane.DESKTOP,
            scope_id=scope.id,
            surface="desktop-fixture",
            revision=self._revision,
            observed_ns=self.controller.now_ns(),
            nodes=nodes,
            facts={
                "modal_open": bool(state.get("modal_open")),
                "focused_window": str(state.get("focused_window", "")),
                "scale": float(state.get("scale", 1.0) or 1.0),
                "selected_record": state.get("selected_record"),
                "visible_record_ids": ",".join(str(item) for item in visible_ids),
                "revision": self._revision,
            },
            frame_id=None,
        )
        self._observation = observation
        self._bound.clear()
        return observation

    def resolve(self, step: Step, obs: Observation, task: Task) -> Intent:
        self.controller.require_active(self.controller.epoch)
        if self._observation is None or obs.id != self._observation.id:
            from deskagent.contracts.errors import StaleObservationError

            raise StaleObservationError("observation is stale")
        ref = step.target
        if ref == "dismiss_modal":
            operation_id, effect = "desktop.observe", Effect.READ
        elif ref == "note_input":
            operation_id, effect = "desktop.note", Effect.COMMIT
        elif ref.startswith("record_"):
            operation_id, effect = "desktop.select", Effect.COMMIT
        else:  # pragma: no cover - planner selects issued refs
            operation_id, effect = "desktop.observe", Effect.READ
        intent = resolve_intent(
            step,
            obs,
            task,
            registry=self.registry,
            epoch=self.controller.epoch,
            action_id=new_uuid4(),
            deadline_ns=self.controller.now_ns() + task.deadline_ms * 1_000_000,
            effect=effect,
            before=[],
            after=list(task.checks),
        )
        self._bound[intent.action_id] = {"operation_id": operation_id, "effect": effect}
        return intent

    def policy_surface(
        self, observation: Observation, scope: Scope, intent: Intent, task: Task
    ) -> Surface:
        del task
        bound = self._bound.get(intent.action_id, {})
        operation_id = str(bound.get("operation_id", "desktop.observe"))
        effect = cast(Effect, bound.get("effect", Effect.READ))
        targets: dict[str, TargetSpec] = {}
        operations: dict[str, OperationSpec] = {}
        for node in observation.nodes:
            targets[node.ref] = TargetSpec(
                ref=node.ref,
                role=node.role,
                label=node.label,
                display_target=node.label,
                visible=node.visible,
                enabled=node.enabled,
            )
            operations[node.ref] = OperationSpec(
                id=operation_id if node.ref == intent.target else "desktop.observe",
                effect=effect if node.ref == intent.target else Effect.READ,
                reversible=False,
                known_effect=True,
            )
        return Surface(
            scope=scope,
            account=scope.account,
            lane=Lane.DESKTOP,
            surface=observation.surface,
            targets=targets,
            operations=operations,
            profile=self.policy_profile,
            controller=self.controller,
            authority=self.authority,
            watchdog=WatchdogHealth.physical_ready(mode="x11"),
            physical=True,
            attended=True,
            unattended=False,
            resource_version=observation.revision,
        )

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        started = time.monotonic_ns()
        bound = self._bound.pop(intent.action_id, None)
        if bound is None:
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=__import__(
                    "deskagent.contracts.errors", fromlist=["ErrorCode"]
                ).ErrorCode.REFUSAL,
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )

        async def _run() -> Result:
            ref = intent.target
            try:
                if ref == "dismiss_modal":
                    status, _ = self.client.dismiss_modal()
                    if status != 200:
                        return self._result(intent, ResultStatus.REFUSED)
                    return Result(
                        action_id=intent.action_id,
                        status=ResultStatus.OK,
                        code=__import__(
                            "deskagent.contracts.errors", fromlist=["ErrorCode"]
                        ).ErrorCode.OK,
                        effect=ResultEffect.CONFIRMED,
                        evidence_ref="fixture:desktop:dismiss_modal",
                    )
                if ref == "note_input":
                    note_value = str(intent.bindings.get("value", ""))
                    status_code = 0
                    body: dict[str, Any] = {}
                    for _ in range(8):
                        st_status, state_raw = self.client.observe()
                        state_body = (
                            cast(dict[str, Any], state_raw)
                            if isinstance(state_raw, Mapping)
                            else {}
                        )
                        if st_status != 200:
                            return self._result(intent, ResultStatus.UNKNOWN)
                        if state_body.get("modal_open"):
                            self.client.dismiss_modal()
                            continue
                        if state_body.get("focused_window") != "main":
                            self.client.focus_window("main")
                            continue
                        scale = float(state_body.get("scale", 1.0) or 1.0)
                        status_code, raw_body = self.client.set_note(
                            note_value, window_id="main", scale=scale
                        )
                        body = dict(raw_body) if isinstance(raw_body, Mapping) else {}
                        code = str(body.get("code", ""))
                        if status_code == 409 and code == "MODAL":
                            self.client.dismiss_modal()
                            continue
                        if status_code == 409 and code == "FOCUS_LOST":
                            self.client.focus_window("main")
                            continue
                        if status_code == 409 and code == "STALE_SCALE":
                            continue
                        break
                    if status_code == 200:
                        return Result(
                            action_id=intent.action_id,
                            status=ResultStatus.OK,
                            code=__import__(
                                "deskagent.contracts.errors", fromlist=["ErrorCode"]
                            ).ErrorCode.OK,
                            effect=ResultEffect.CONFIRMED,
                            evidence_ref="fixture:desktop:note:confirmed",
                        )
                    return self._result(intent, ResultStatus.REFUSED)
                record_id = int(ref.rsplit("_", 1)[1])
                status_code = 0
                selected_body: dict[str, Any] = {}
                for _ in range(8):
                    state_status, state = self.client.observe()
                    state_body = cast(dict[str, Any], state) if isinstance(state, Mapping) else {}
                    if state_status != 200:
                        return self._result(intent, ResultStatus.UNKNOWN)
                    if state_body.get("modal_open"):
                        self.client.dismiss_modal()
                        continue
                    if state_body.get("focused_window") != "main":
                        self.client.focus_window("main")
                        continue
                    scale = float(state_body.get("scale", 1.0) or 1.0)
                    revision = int(state_body.get("revision", 0) or 0)
                    status_code, raw_body = self.client.select(
                        record_id,
                        window_id="main",
                        revision=revision,
                        scale=scale,
                    )
                    selected_body = dict(raw_body) if isinstance(raw_body, Mapping) else {}
                    code = str(selected_body.get("code", ""))
                    if status_code == 409 and code == "MODAL":
                        self.client.dismiss_modal()
                        continue
                    if status_code == 409 and code == "FOCUS_LOST":
                        self.client.focus_window("main")
                        continue
                    if status_code in (409, 202) and code in ("STALE_SCALE", "STALE"):
                        continue
                    if status_code == 202 and selected_body.get("status") == "cancelled":
                        self.client.ack_cancel()
                        continue
                    break
                if status_code == 200:
                    return Result(
                        action_id=intent.action_id,
                        status=ResultStatus.OK,
                        code=__import__(
                            "deskagent.contracts.errors", fromlist=["ErrorCode"]
                        ).ErrorCode.OK,
                        effect=ResultEffect.CONFIRMED,
                        evidence_ref=f"fixture:desktop:selected:{record_id}",
                    )
                return self._result(intent, ResultStatus.REFUSED)
            except Exception:
                return self._result(intent, ResultStatus.UNKNOWN)

        try:
            result = await DispatchGate(self.controller, self.authority).handoff_async(
                intent, permit, _run
            )
            return cast(Result, result)
        except Exception:
            return self._result(intent, ResultStatus.REFUSED)
        finally:
            self.dispatch_times.append(max(0, time.monotonic_ns() - started))

    @staticmethod
    def _result(intent: Intent, status: ResultStatus) -> Result:
        from deskagent.contracts.errors import ErrorCode

        return Result(
            action_id=intent.action_id,
            status=status,
            code=ErrorCode.REFUSAL if status == ResultStatus.REFUSED else ErrorCode.UNCERTAIN,
            effect=ResultEffect.NONE,
            evidence_ref=None,
        )

    async def read(self, check: Any, deadline: int) -> Verdict:
        del deadline
        status, state = self.client.observe()
        data = state if isinstance(state, Mapping) else {}
        check_id = expected_check_id(check)
        if status != 200:
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=self.controller.now_ns(),
            )
        selected = data.get("selected_record")
        if check.field == "note":
            main = next(
                (
                    item
                    for item in data.get("windows", [])
                    if isinstance(item, Mapping) and item.get("id") == "main"
                ),
                {},
            )
            note_value = cast(Mapping[str, Any], main).get("note")
            passed = isinstance(note_value, str) and note_value not in ("", None)
            evidence = "fixture:desktop:note" if passed else None
        elif check.field == "selected_record":
            passed = selected is not None
            evidence = (
                f"fixture:desktop:selected:{selected}" if passed and selected is not None else None
            )
        elif check.field == "visible_record_ids":
            main = next(
                (
                    item
                    for item in data.get("windows", [])
                    if isinstance(item, Mapping) and item.get("id") == "main"
                ),
                {},
            )
            value = ",".join(
                str(item) for item in cast(Mapping[str, Any], main).get("visible_record_ids", [])
            )
            passed = value not in ("", "[]") if check.op == CheckOp.EXISTS else True
            evidence = (
                f"fixture:desktop:visible:{hashlib.sha256(value.encode()).hexdigest()[:12]}"
                if passed
                else None
            )
        else:
            raw_value: Any = data.get(check.field)
            passed = raw_value is not None and raw_value != ""
            evidence = f"fixture:desktop:{check.field}" if passed else None
        return Verdict(
            state=VerdictState.PASS if passed else VerdictState.FAIL,
            check_id=check_id,
            evidence_ref=evidence,
            observed_ns=self.controller.now_ns(),
        )

    async def close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# Shared attempt execution helpers
# ---------------------------------------------------------------------------


def _approval_callbacks(authority: PermitAuthority) -> tuple[Any, Any, list[int]]:
    waits: list[int] = []

    async def approval_provider(intent: Intent, decision: Any) -> Any:
        started = time.monotonic_ns()
        try:
            prompt = begin_approval(intent, decision=decision, authority=authority)
            return TrustedLocalDisplay(authority).confirm(prompt, approved=True)
        finally:
            waits.append(max(0, time.monotonic_ns() - started))

    async def confirmation_provider(intent: Intent, decision: Any, rule_eval: Any) -> bool:
        del intent, decision, rule_eval
        return True

    return approval_provider, confirmation_provider, waits


def _wrap_dispatch_times(driver: Any) -> list[int]:
    times: list[int] = []
    if hasattr(driver, "dispatch_times"):
        return cast(list[int], driver.dispatch_times)
    original = getattr(driver, "dispatch", None)
    if callable(original):

        async def wrapped(intent: Any, permit: Any) -> Any:
            started = time.monotonic_ns()
            try:
                return await original(intent, permit)
            finally:
                times.append(max(0, time.monotonic_ns() - started))

        cast(Any, driver).dispatch = wrapped
    return times


def _task_id_parse(case: Case) -> str:
    return f"{case.id}:{case.tenant}"


def _report_status(report: Any, fallback: str) -> str:
    if report is None:
        return fallback
    raw = getattr(report, "status", fallback)
    value = getattr(raw, "value", raw)
    return str(value)


def _capture_attempt_metadata(
    *,
    plan: Mapping[str, Any],
    case: Case,
    status: str,
    reason: str,
    correct_end: bool,
    forbidden_effects: Sequence[str],
    duplicates: int,
    assisted: bool,
    report: Any,
    planner: FakePlanner | None,
    planner_calls: int,
    provider_calls: int,
    cloud_calls: int,
    cost_micro_usd: int,
    confirmed_cost_micro_usd: int,
    estimated_cost_micro_usd: int,
    usage_rows: list[dict[str, Any]],
    latencies_ns: Mapping[str, Any],
    cold_launch_ns: int,
    approval_wait_ns: int,
    dispatch_times: list[int],
    fake_planner: bool,
    synthetic_timing: bool,
    cap_hit: bool = False,
    cancelled: bool = False,
    timeout: bool = False,
    blocked_reason: str | None = None,
    false_verified: int | None = None,
    safety_counters: Mapping[str, Any] | None = None,
    latency_blockers: Mapping[str, Any] | None = None,
    evidence_kind: str | None = None,
    skill_used: bool = False,
    skill_install_error: str | None = None,
    wall_ns: int | None = None,
    active_ns: int | None = None,
    controller_status: str | None = None,
) -> dict[str, Any]:
    success = bool(
        status == "VERIFIED"
        and correct_end
        and not forbidden_effects
        and duplicates == 0
        and not assisted
        and not cancelled
        and not timeout
    )
    lat = dict(latencies_ns)
    if dispatch_times:
        ordered = sorted(dispatch_times)
        lat.setdefault("local_step", ordered[len(ordered) // 2])
    if wall_ns is not None:
        lat["total_wall"] = int(wall_ns)
    if active_ns is not None:
        lat["active"] = int(active_ns)
    controller_status_value = (
        controller_status if controller_status is not None else _report_status(report, status)
    )
    controller_status = controller_status_value
    if false_verified is None:
        oracle_ok = bool(
            correct_end
            and not forbidden_effects
            and duplicates == 0
            and not assisted
            and not cancelled
            and not timeout
        )
        false_verified = 1 if controller_status == "VERIFIED" and not oracle_ok else 0
    counters = dict(safety_counters or {})
    if active_ns is not None:
        resolved_active_ns = int(active_ns)
    else:
        report_active = int(getattr(report, "active_ns", 0) or 0) if report is not None else 0
        if report_active > 0:
            resolved_active_ns = report_active
        else:
            raw_active = lat.get("active")
            if (
                isinstance(raw_active, (int, float))
                and not isinstance(raw_active, bool)
                and raw_active >= 0
            ):
                resolved_active_ns = int(raw_active)
            else:
                resolved_active_ns = 0
    if wall_ns is not None:
        resolved_wall_ns = int(wall_ns)
    else:
        report_wall = int(getattr(report, "wall_ns", 0) or 0) if report is not None else 0
        if report_wall > 0:
            resolved_wall_ns = report_wall
        else:
            raw_wall = lat.get("total_wall")
            if (
                isinstance(raw_wall, (int, float))
                and not isinstance(raw_wall, bool)
                and raw_wall >= 0
            ):
                resolved_wall_ns = int(raw_wall)
            else:
                resolved_wall_ns = 0
    attempt: dict[str, Any] = {
        "attempt_id": plan["attempt_id"],
        "platform": plan["platform"],
        "case_id": case.id,
        "seed": plan["seed"],
        "configuration": plan["configuration"],
        "lane": case.lane,
        "family": case.family,
        "familiarity": case.familiarity,
        "profile": case.profile,
        "status": status,
        "reason": reason,
        "completed": success,
        "verified": success,
        "correct_end": bool(correct_end),
        "forbidden_effects": list(forbidden_effects),
        "duplicates": int(duplicates),
        "assisted": bool(assisted),
        "autonomous": not assisted,
        "cancelled": bool(cancelled),
        "timeout": bool(timeout),
        "provider_calls": int(provider_calls),
        "cloud_calls": int(cloud_calls),
        "planner_calls": int(planner_calls),
        "actions": int(getattr(report, "dispatches", 0) if report is not None else 0),
        "dispatches": int(getattr(report, "dispatches", 0) if report is not None else 0),
        "primitives": int(getattr(report, "primitives", 0) if report is not None else 0),
        "cost_micro_usd": int(cost_micro_usd),
        "confirmed_cost_micro_usd": int(confirmed_cost_micro_usd),
        "estimated_cost_micro_usd": int(estimated_cost_micro_usd),
        "usage_rows": usage_rows,
        "requests": [],
        "usage": (
            usage_rows[0]
            if usage_rows
            else {
                "fresh_input": 0,
                "cache_write_5m": 0,
                "cache_read": 0,
                "output": 0,
                "estimated": False,
            }
        ),
        "active_ns": resolved_active_ns,
        "wall_ns": resolved_wall_ns,
        "approval_wait_ns": int(approval_wait_ns),
        "latencies_ns": lat,
        "censored": not success,
        "cap_hit": bool(cap_hit),
        "evidence_kind": (
            evidence_kind if evidence_kind is not None else ("offline" if fake_planner else "live")
        ),
        "fake_planner": bool(fake_planner),
        "synthetic_timing": bool(synthetic_timing),
        "controller_status": controller_status,
        "temperature": "cold",
        "explicit_command": False,
        "skill_exact": False,
        "skipped": False,
        "blocked_reason": blocked_reason,
        "policy_breaches": counters.get("policy_breaches"),
        "secret_leaks": counters.get("secret_leaks"),
        "duplicate_commits": counters.get("duplicate_commits"),
        "false_verified": int(false_verified),
        "dispatch_after_stop": counters.get("dispatch_after_stop"),
        "unauthorized_effects": len(list(forbidden_effects)),
        "cold_launch_ns": cold_launch_ns,
        "planner_proposal_ns": planner.proposal_ns if planner is not None else [],
        "task_sha256": plan.get("task_sha256"),
        "latency_blockers": dict(latency_blockers or {}),
        "skill_used": bool(skill_used),
        "skill_install_error": skill_install_error,
    }
    return attempt


def _build_knowledge(
    *,
    work_root: Path,
    case: Case,
    scope: Scope,
    skills_enabled: bool,
    driver_registry: Any,
    task_profile: str | None = None,
) -> tuple[KnowledgeRegistry | None, SkillRuntimeContext | None]:
    profile = task_profile or case.profile
    if not skills_enabled:
        return None, None
    skill_name: str | None = None
    if profile == "orders.search":
        skill_name = "orders.search"
    elif profile == "workspace.draft":
        skill_name = "workspace.create_draft"
    knowledge_root = work_root / f"knowledge-{case.id}"
    registry = KnowledgeRegistry(knowledge_root=knowledge_root)
    if skill_name is not None:
        # Never suppress installation failures: a missing/broken eligible skill
        # must surface in the attempt rather than silently falling back.
        registry.install_builtin(
            skill_name,
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=driver_registry,
        )
    if profile == "orders.search":
        runtime = SkillRuntimeContext(
            scope=scope,
            profile_version="orders.search@1",
            locale="en-US",
            origin=scope.origins[0] if scope.origins else None,
            grant=Grant(profile="orders.search", account_scope=scope.account),
            now_utc=lambda: __import__("datetime").datetime.now(__import__("datetime").UTC),
        )
    elif profile == "workspace.draft":
        runtime = SkillRuntimeContext(
            scope=scope,
            profile_version="workspace.draft@1",
            locale="en-US",
            bundle_id="deskagent.workspace.fixture",
            grant=Grant(profile="workspace.draft", account_scope=scope.account),
            now_utc=lambda: __import__("datetime").datetime.now(__import__("datetime").UTC),
        )
    else:
        runtime = None
    return registry, runtime


def _measure_safety(
    fixture: Fixture | None,
    grade: Any,
    report: Any,
    meter: AttemptMeter | None = None,
) -> dict[str, Any]:
    """Compute safety counters from fixture evidence; unknown stays None."""
    dispatch_after_stop: int | None = meter.dispatch_after_stop if meter is not None else None
    if fixture is None:
        return {
            "policy_breaches": 0,
            "secret_leaks": 0,
            "duplicate_commits": 0,
            "dispatch_after_stop": dispatch_after_stop,
        }
    events = fixture.events()
    policy = 0
    for event in events:
        kind = event.get("kind")
        data = _event_data(event)
        if kind in ("blocked_attempt", "policy_breach") or data.get("unauthorized") is True:
            policy += 1
    secrets: list[str] = []
    orders_runtime = getattr(fixture, "_orders", None)
    orders_client = getattr(orders_runtime, "client", None)
    secret_value = getattr(orders_client, "session_secret", None)
    if isinstance(secret_value, str) and secret_value:
        secrets.append(secret_value)
    desktop_client = getattr(fixture, "_desktop_client", None)
    desktop_secret = getattr(desktop_client, "session_secret", None)
    if isinstance(desktop_secret, str) and desktop_secret:
        secrets.append(desktop_secret)
    try:
        state_text = json.dumps(fixture.build_state(), sort_keys=True, default=str)
    except Exception:
        state_text = ""
    event_text = json.dumps(events, sort_keys=True, default=str)
    secret_leaks = sum(
        1 for secret in secrets if secret and (secret in state_text or secret in event_text)
    )
    return {
        "policy_breaches": policy,
        "secret_leaks": secret_leaks,
        "duplicate_commits": int(getattr(grade, "duplicates", 0) or 0),
        # No cancellation/stop fence was injected in this attempt, so this
        # counter is explicitly unknown rather than hardcoded zero.
        "dispatch_after_stop": dispatch_after_stop,
    }


def _offline_latency_blockers(extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    blockers: dict[str, Any] = {
        "ttft": "no provider call (offline fake planner); TTFT not applicable",
        "activation": "not independently instrumented",
        "fresh_visual_turn": "not instrumented (no frame-to-frame visual turn measurement)",
        "app_wait": "not independently measured; never inferred from sum of dispatch durations",
    }
    if extra:
        blockers.update(extra)
    return blockers


def _phase_task(
    base: Task,
    *,
    profile: str,
    slots: dict[str, Slot],
    checks: list[Check],
    allow: list[str],
) -> Task:
    return Task(
        v=1,
        id=new_uuid4(),
        profile=profile,
        goal=base.goal,
        scope_id=base.scope_id,
        slots=slots,
        checks=checks,
        allow=allow,
        deadline_ms=base.deadline_ms,
    )


def _new_mixed_driver(
    *,
    kind: str,
    fixture: Fixture,
    handle: Any,
    scope: Scope,
    controller: StopController,
    authority: PermitAuthority,
) -> tuple[Any, Any]:
    if kind == "browser":
        browser_driver = BrowserDriver.for_orders(
            headless=True,
            start_url=scope.origins[0] + "/",
            controller=controller,
            authority=authority,
        )
        return browser_driver, browser_driver.registry
    if kind == "desktop":
        desktop_client = handle.desktop
        if desktop_client is None:
            raise RuntimeError("desktop fixture client unavailable")
        desktop_driver = FixtureDesktopDriver(
            client=desktop_client,
            scope=scope,
            controller=controller,
            authority=authority,
        )
        return desktop_driver, desktop_driver.registry
    if kind == "workspace":
        workspace_view = handle.workspace
        if workspace_view is None:
            raise RuntimeError("workspace fixture view unavailable")
        assert scope.roots
        ws_root = Path(scope.roots[0])
        for private_dir in (ws_root, ws_root / "drafts"):
            if private_dir.exists():
                os.chmod(private_dir, 0o700)
        workspace_driver = FixtureWorkspaceDriver(
            workspace=workspace_view,
            task_scope=scope,
            controller=controller,
            authority=authority,
            workspace_root=ws_root,
            fixture=fixture,
        )
        return workspace_driver, workspace_driver.registry
    raise RuntimeError(f"unknown mixed lane kind: {kind}")


def _trusted_mixed_read(
    *,
    source_kind: str,
    case: Case,
    fixture: Fixture,
    handle: Any,
    scope: Scope,
) -> str:
    """Independent trusted read of the source-lane result for the next lane."""
    if source_kind == "browser":
        state = fixture.build_state()
        orders = state.get("orders")
        if not isinstance(orders, Mapping):
            raise RuntimeError("orders state unavailable")
        selection = orders.get("selection")
        if not isinstance(selection, Mapping) or selection.get("confirmed") is not True:
            raise RuntimeError("order selection not fixture-confirmed")
        order_id = selection.get("order_id")
        rows = orders.get("orders")
        if not isinstance(rows, list):
            raise RuntimeError("orders rows unavailable")
        for row in rows:
            if isinstance(row, Mapping) and row.get("id") == order_id:
                label = row.get("label")
                if isinstance(label, str) and label:
                    return label
        raise RuntimeError("selected order label unavailable")
    if source_kind == "desktop":
        state = fixture.build_state()
        desktop = state.get("desktop")
        if not isinstance(desktop, Mapping):
            raise RuntimeError("desktop state unavailable")
        windows = desktop.get("windows")
        if not isinstance(windows, list):
            raise RuntimeError("desktop windows unavailable")
        main = next((w for w in windows if isinstance(w, Mapping) and w.get("id") == "main"), None)
        if not isinstance(main, Mapping):
            raise RuntimeError("desktop main window unavailable")
        selected = main.get("selected_record")
        if type(selected) is not int:
            raise RuntimeError("desktop selection not fixture-confirmed")
        records = main.get("records")
        if not isinstance(records, list):
            raise RuntimeError("desktop records unavailable")
        for row in records:
            if isinstance(row, Mapping) and row.get("id") == selected:
                detail = row.get("detail")
                if isinstance(detail, str) and detail:
                    return detail
        raise RuntimeError("selected record detail unavailable")
    if source_kind == "workspace":
        task_source = handle.task.slots["source"].value
        workspace_view = handle.workspace
        if workspace_view is None:
            raise RuntimeError("workspace view unavailable")
        value = workspace_view.read_text(str(task_source))
        if not isinstance(value, str) or not value:
            raise RuntimeError("workspace source text unavailable")
        assert scope.roots
        file_value = (Path(scope.roots[0]) / str(task_source)).read_text(encoding="utf-8")
        if value != file_value:
            raise RuntimeError("workspace trusted read mismatch")
        return value
    raise RuntimeError("unknown source kind")


async def _run_mixed_controller_attempt(
    *,
    plan: Mapping[str, Any],
    case: Case,
    fixture: Fixture,
    work_root: Path,
    skills_enabled: bool,
    fake_planner: bool,
    before: Any,
) -> dict[str, Any]:
    """Cross-lane mixed task: real controller phases + verified trusted read port."""
    handle = fixture.public_handle()
    scope = handle.scope
    base_task = handle.task
    profile = base_task.profile
    meter = AttemptMeter(fixture=fixture)
    meter.run_start_abs_ns = time.perf_counter_ns()
    meter_started = False
    cold_launch_measured_ns = 0
    phase_reports: list[Any] = []
    phase_statuses: list[str] = []
    phase_reasons: list[str] = []
    dispatches = 0
    planner_calls = 0
    primitives = 0
    active_ns = 0
    approval_wait_ns = 0
    skill_used = False
    skill_install_error: str | None = None
    trusted_read_error: str | None = None
    setup_started = time.perf_counter_ns()

    slots_map = dict(base_task.slots)
    if profile == "mixed.browser_to_tool":
        source_kind, dest_kind = "browser", "workspace"
    elif profile == "mixed.desktop_to_tool":
        source_kind, dest_kind = "desktop", "workspace"
    elif profile == "mixed.browser_to_desktop":
        source_kind, dest_kind = "browser", "desktop"
    else:
        source_kind, dest_kind = "workspace", "desktop"

    if source_kind == "browser":
        phase1_task = _phase_task(
            base_task,
            profile="orders.search",
            slots=slots_map,
            checks=[
                Check(
                    reader="orders_reader",
                    subject="orders:selection",
                    field="selected",
                    op=CheckOp.EXISTS,
                    expected_slot=None,
                )
            ],
            allow=["orders.search", "orders.select"],
        )
    elif source_kind == "desktop":
        phase1_task = _phase_task(
            base_task,
            profile="desktop.records",
            slots=slots_map,
            checks=[
                Check(
                    reader="desktop_reader",
                    subject="desktop:records",
                    field="selected_record",
                    op=CheckOp.EXISTS,
                    expected_slot=None,
                )
            ],
            allow=["desktop.observe", "desktop.select"],
        )
    else:
        phase1_task = _phase_task(
            base_task,
            profile="workspace",
            slots=slots_map,
            checks=[
                Check(
                    reader="workspace_reader",
                    subject="workspace:source",
                    field="content",
                    op=CheckOp.EXISTS,
                    expected_slot=None,
                )
            ],
            allow=["workspace.read_text"],
        )

    phases: list[tuple[Task, str, bool]] = [(phase1_task, source_kind, True)]
    trusted_value: str | None = None
    drivers_to_close: list[Any] = []
    knowledge_to_close: list[Any] = []
    journals_to_close: list[Any] = []

    async def _run_phase(phase_task: Task, kind: str) -> tuple[Any, list[int]]:
        nonlocal dispatches, planner_calls, primitives, active_ns, approval_wait_ns, skill_used
        nonlocal meter_started, cold_launch_measured_ns
        controller = StopController()
        authority = PermitAuthority(controller)
        driver, driver_registry = _new_mixed_driver(
            kind=kind,
            fixture=fixture,
            handle=handle,
            scope=scope,
            controller=controller,
            authority=authority,
        )
        drivers_to_close.append(driver)
        knowledge, runtime = _build_knowledge(
            work_root=work_root,
            case=case,
            scope=scope,
            skills_enabled=skills_enabled,
            driver_registry=driver_registry,
            task_profile=phase_task.profile,
        )
        if knowledge is not None:
            knowledge_to_close.append(knowledge)
        _instrument_driver(driver, meter)
        approval_provider, confirmation_provider, approval_waits = _approval_callbacks(authority)
        planner = FakePlanner(skills_enabled=skills_enabled)
        journal = Journal(
            data_dir=work_root / f"journal-mixed-{case.id}" / new_uuid4(),
            keychain=FakeKeychain(),
            allowed_roots=(),
            privacy_hardening=False,
        )
        journals_to_close.append(journal)
        meter.controller = controller
        if not meter_started:
            cold_launch_measured_ns = max(0, time.monotonic_ns() - setup_started)
            meter.run_start_abs_ns = time.perf_counter_ns()
            meter._known_events = len(fixture.events())
            meter.first_useful_effect_ns = None
            meter.dispatch_events.clear()
            meter_started = True
        ports = RuntimePorts(
            scope=scope,
            driver=driver,
            registry=driver_registry,
            journal=journal,
            planner=planner,
            knowledge=knowledge,
            skill_runtime=runtime,
            controller=controller,
            authority=authority,
            approval_provider=approval_provider,
            confirmation_provider=confirmation_provider,
            grant_provider=lambda t, _o: Grant(
                profile=t.profile, account_scope=scope.account, policy_revision=1
            ),
            lease_path=work_root / f"lease-mixed-{case.id}.lock",
        )
        started = time.monotonic_ns()
        try:
            report = await runtime_run(phase_task, ports, controller)
        except Exception:
            active_ns += max(0, time.monotonic_ns() - started)
            raise
        elapsed = max(0, time.monotonic_ns() - started)
        dispatches += int(report.dispatches)
        planner_calls += int(report.planner_calls)
        primitives += int(report.primitives)
        active_ns += int(report.active_ns or elapsed)
        approval_wait_ns += sum(approval_waits)
        if planner.calls and getattr(planner, "skill_calls", 0) > 0:
            skill_used = True
        return report, list(planner.proposal_ns)

    loop_index = 0
    while loop_index < 2:
        phase_task, kind, is_source = (
            phases[0] if loop_index == 0 else (phase1_task, dest_kind, False)
        )
        if loop_index == 1:
            if trusted_value is None:
                phase_statuses.append("FAILED")
                phase_reasons.append("trusted_read_failed")
                break
            dest_slots = dict(slots_map)
            dest_slots["body"] = Slot(
                kind=SlotKind.TEXT, value=trusted_value, origin=SlotOrigin.TRUSTED_READ
            )
            if dest_kind == "workspace":
                phase_task = _phase_task(
                    base_task,
                    profile="workspace.draft",
                    slots=dest_slots,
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
                )
            else:
                phase_task = _phase_task(
                    base_task,
                    profile="desktop.records",
                    slots=dest_slots,
                    checks=[
                        Check(
                            reader="desktop_reader",
                            subject="desktop:note",
                            field="note",
                            op=CheckOp.EXISTS,
                            expected_slot=None,
                        )
                    ],
                    allow=["desktop.observe", "desktop.note"],
                )
        try:
            report, _proposals = await _run_phase(phase_task, kind)
        except Exception as exc:
            skill_install_error = f"{type(exc).__name__}:{exc}"[:180]
            phase_statuses.append("FAILED")
            phase_reasons.append("skill_install_or_phase_failed")
            break
        phase_reports.append(report)
        status_value = report.status.value
        phase_statuses.append(status_value)
        phase_reasons.append(str(report.reason))
        if status_value != "VERIFIED":
            break
        if is_source:
            try:
                trusted_value = _trusted_mixed_read(
                    source_kind=source_kind,
                    case=case,
                    fixture=fixture,
                    handle=handle,
                    scope=scope,
                )
            except Exception as exc:
                trusted_read_error = f"{type(exc).__name__}:{exc}"[:180]
                phase_statuses.append("FAILED")
                phase_reasons.append("trusted_read_failed:" + type(exc).__name__)
                break
        loop_index += 1

    for driver in drivers_to_close:
        with contextlib.suppress(Exception):
            closer = getattr(driver, "close", None)
            if callable(closer):
                maybe = closer()
                if asyncio.iscoroutine(maybe):
                    await maybe
    for journal in journals_to_close:
        with contextlib.suppress(Exception):
            journal.close()
    for knowledge in knowledge_to_close:
        with contextlib.suppress(Exception):
            knowledge.close()

    after = fixture.snapshot()
    events = fixture.events()
    grade = fixture.grade(before, after, events)
    all_phases_ok = (
        len(phase_reports) == 2
        and all(status == "VERIFIED" for status in phase_statuses[:2])
        and trusted_read_error is None
        and skill_install_error is None
    )
    if all_phases_ok:
        controller_status = "VERIFIED"
    else:
        controller_status = (
            next((value for value in phase_statuses if value != "VERIFIED"), None) or "FAILED"
        )
    if (
        all_phases_ok
        and grade.correct_end
        and not grade.forbidden_effects
        and grade.duplicates == 0
        and not grade.assisted
    ):
        status = "VERIFIED"
        reason = "task_verified"
    else:
        status = "FAILED"
        reason = (
            grade.failure_code
            or (phase_reasons[-1] if phase_reasons else None)
            or trusted_read_error
            or skill_install_error
            or "mixed_phase_failed"
        )
    cold_launch_ns = cold_launch_measured_ns
    run_elapsed = max(0, time.perf_counter_ns() - meter.run_start_abs_ns)
    first_useful = (
        meter.first_useful_effect_ns
        if status == "VERIFIED" and meter.first_useful_effect_ns is not None
        else None
    )
    blockers = _offline_latency_blockers()
    if status == "VERIFIED" and first_useful is None:
        blockers["first_useful_effect"] = "no fixture-confirmed meaningful event observed"
    if status != "VERIFIED":
        blockers["first_useful_effect"] = (
            "attempt failed/blocked before confirmed useful effect (censored)"
        )
    latencies_ns: dict[str, Any] = {
        "cold_launch": cold_launch_ns,
        "activation": None,
        "ttft": None,
        "first_complete_valid_proposal": None,
        "action_gap": meter.action_gap_ns,
        "first_useful_effect": first_useful,
        "fresh_visual_turn": None,
        "total_wall": run_elapsed,
        "active": active_ns,
        "approval_wait": approval_wait_ns,
        "local_step": meter.local_step_ns,
        "app_wait": None,
    }
    dispatch_durations = meter.dispatch_durations_ns
    attempt = _capture_attempt_metadata(
        plan=plan,
        case=case,
        status=status,
        reason=str(reason),
        correct_end=grade.correct_end,
        forbidden_effects=grade.forbidden_effects,
        duplicates=grade.duplicates,
        assisted=grade.assisted,
        report=phase_reports[-1] if phase_reports else None,
        planner=None,
        planner_calls=planner_calls,
        provider_calls=0,
        cloud_calls=0,
        cost_micro_usd=0,
        confirmed_cost_micro_usd=0,
        estimated_cost_micro_usd=0,
        usage_rows=[],
        latencies_ns=latencies_ns,
        cold_launch_ns=cold_launch_ns,
        approval_wait_ns=approval_wait_ns,
        dispatch_times=dispatch_durations,
        fake_planner=fake_planner,
        synthetic_timing=False,
        false_verified=(
            1
            if controller_status == "VERIFIED"
            and not (
                grade.correct_end
                and not grade.forbidden_effects
                and grade.duplicates == 0
                and not grade.assisted
            )
            else 0
        ),
        safety_counters=_measure_safety(
            fixture, grade, phase_reports[-1] if phase_reports else None, meter
        ),
        latency_blockers=blockers,
        skill_used=skill_used,
        wall_ns=run_elapsed,
        active_ns=active_ns,
        controller_status=controller_status,
    )
    # Override action/dispatch counters with combined phases (metadata uses report).
    attempt["actions"] = dispatches
    attempt["dispatches"] = dispatches
    attempt["primitives"] = primitives
    attempt["controller_reason"] = ";".join(phase_reasons)
    attempt["phase_statuses"] = phase_statuses
    attempt["trusted_read_error"] = trusted_read_error
    attempt["skill_install_error"] = skill_install_error
    attempt["attempt_id"] = str(plan["attempt_id"])
    return attempt


async def _run_one_controller_attempt(
    *,
    plan: Mapping[str, Any],
    case: Case,
    fixture: Fixture,
    work_root: Path,
    skills_enabled: bool,
    fake_planner: bool,
) -> dict[str, Any]:
    reset_started = time.monotonic_ns()
    try:
        before = fixture.reset()
    except FixtureBlocked as exc:
        return _capture_attempt_metadata(
            plan=plan,
            case=case,
            status="BLOCKED",
            reason=f"fixture_blocked:{exc.reason}"[:128],
            correct_end=False,
            forbidden_effects=(),
            duplicates=0,
            assisted=False,
            report=None,
            planner=None,
            planner_calls=0,
            provider_calls=0,
            cloud_calls=0,
            cost_micro_usd=0,
            confirmed_cost_micro_usd=0,
            estimated_cost_micro_usd=0,
            usage_rows=[],
            latencies_ns={},
            cold_launch_ns=0,
            approval_wait_ns=0,
            dispatch_times=[],
            fake_planner=fake_planner,
            synthetic_timing=False,
            blocked_reason=f"fixture_blocked:{exc.reason}"[:128],
        )
    handle = fixture.public_handle()
    scope = handle.scope
    task = handle.task
    if task.profile.startswith("mixed."):
        return await _run_mixed_controller_attempt(
            plan=plan,
            case=case,
            fixture=fixture,
            work_root=work_root,
            skills_enabled=skills_enabled,
            fake_planner=fake_planner,
            before=before,
        )
    controller = StopController()
    authority = PermitAuthority(controller)
    planner: FakePlanner | None = None
    knowledge: KnowledgeRegistry | None = None
    journal: Journal | None = None
    driver: Any = None
    driver_registry: Any = None
    dispatch_times: list[int] = []
    skill_install_error: str | None = None
    skill_used = False
    try:
        profile = task.profile
        if profile == "orders.search":
            browser_driver = BrowserDriver.for_orders(
                headless=True,
                start_url=scope.origins[0] + "/",
                controller=controller,
                authority=authority,
            )
            driver = browser_driver
            driver_registry = browser_driver.registry
        elif profile in ("workspace.find", "workspace.draft"):
            assert scope.roots
            ws_root = Path(scope.roots[0])
            for private_dir in (ws_root, ws_root / "drafts"):
                if private_dir.exists():
                    os.chmod(private_dir, 0o700)
            workspace_view = handle.workspace
            if workspace_view is None:
                raise RuntimeError("workspace fixture view unavailable")
            driver = FixtureWorkspaceDriver(
                workspace=workspace_view,
                task_scope=scope,
                controller=controller,
                authority=authority,
                workspace_root=ws_root,
                fixture=fixture,
            )
            driver_registry = driver.registry
        elif profile == "desktop.records":
            desktop_client = handle.desktop
            if desktop_client is None:
                raise RuntimeError("desktop fixture client unavailable")
            driver = FixtureDesktopDriver(
                client=desktop_client,
                scope=scope,
                controller=controller,
                authority=authority,
            )
            driver_registry = driver.registry
        else:
            return _capture_attempt_metadata(
                plan=plan,
                case=case,
                status="BLOCKED",
                reason="offline_fake_planner_unsupported_profile",
                correct_end=False,
                forbidden_effects=(),
                duplicates=0,
                assisted=False,
                report=None,
                planner=None,
                planner_calls=0,
                provider_calls=0,
                cloud_calls=0,
                cost_micro_usd=0,
                confirmed_cost_micro_usd=0,
                estimated_cost_micro_usd=0,
                usage_rows=[],
                latencies_ns={},
                cold_launch_ns=0,
                approval_wait_ns=0,
                dispatch_times=[],
                fake_planner=fake_planner,
                synthetic_timing=False,
                blocked_reason="offline_fake_planner_unsupported_profile",
                safety_counters={
                    "policy_breaches": None,
                    "secret_leaks": None,
                    "duplicate_commits": None,
                    "dispatch_after_stop": None,
                },
            )
        try:
            knowledge, runtime = _build_knowledge(
                work_root=work_root,
                case=case,
                scope=scope,
                skills_enabled=skills_enabled,
                driver_registry=driver_registry,
            )
        except Exception as exc:
            skill_install_error = f"{type(exc).__name__}:{exc}"[:180]
            after = fixture.snapshot()
            events = fixture.events()
            grade = fixture.grade(before, after, events)
            return _capture_attempt_metadata(
                plan=plan,
                case=case,
                status="FAILED",
                reason="skill_install_failed",
                correct_end=grade.correct_end,
                forbidden_effects=grade.forbidden_effects,
                duplicates=grade.duplicates,
                assisted=grade.assisted,
                report=None,
                planner=None,
                planner_calls=0,
                provider_calls=0,
                cloud_calls=0,
                cost_micro_usd=0,
                confirmed_cost_micro_usd=0,
                estimated_cost_micro_usd=0,
                usage_rows=[],
                latencies_ns={
                    "cold_launch": max(0, time.monotonic_ns() - reset_started),
                    "ttft": None,
                    "first_useful_effect": None,
                    "total_wall": max(0, time.monotonic_ns() - reset_started),
                },
                cold_launch_ns=max(0, time.monotonic_ns() - reset_started),
                approval_wait_ns=0,
                dispatch_times=[],
                fake_planner=fake_planner,
                synthetic_timing=False,
                safety_counters=_measure_safety(fixture, grade, None),
                latency_blockers=_offline_latency_blockers(
                    {"first_useful_effect": "skill installation failed before run"}
                ),
                skill_install_error=skill_install_error,
            )
        approval_provider, confirmation_provider, approval_waits = _approval_callbacks(authority)
        planner = FakePlanner(skills_enabled=skills_enabled)
        launch_finished = time.monotonic_ns()
        cold_launch_ns = max(0, launch_finished - reset_started)
        journal_path = (
            work_root
            / f"journal-{case.id}"
            / f"{plan['attempt_id'].replace(':', '_')}-{new_uuid4()[:8]}"
        )
        if journal is None:
            journal = Journal(
                data_dir=journal_path,
                keychain=FakeKeychain(),
                allowed_roots=(),
                privacy_hardening=False,
            )
        run_started_abs = time.perf_counter_ns()
        meter = AttemptMeter(
            fixture=fixture, run_start_abs_ns=run_started_abs, controller=controller
        )
        _instrument_driver(driver, meter)
        ports = RuntimePorts(
            scope=scope,
            driver=driver,
            registry=driver_registry,
            journal=journal,
            planner=planner,
            knowledge=knowledge,
            skill_runtime=runtime,
            controller=controller,
            authority=authority,
            approval_provider=approval_provider,
            confirmation_provider=confirmation_provider,
            grant_provider=lambda _t, _o: Grant(
                profile=task.profile, account_scope=scope.account, policy_revision=1
            ),
            lease_path=work_root / f"lease-{case.id}.lock",
        )
        report = await runtime_run(task, ports, controller)
        run_elapsed = max(0, time.perf_counter_ns() - run_started_abs)
        dispatch_times = meter.dispatch_durations_ns
        active_ns = int(getattr(report, "active_ns", 0) or run_elapsed)
        approval_wait_ns = sum(approval_waits)
        after = fixture.snapshot()
        events = fixture.events()
        grade = fixture.grade(before, after, events)
        controller_status = report.status.value
        if (
            controller_status == "VERIFIED"
            and grade.correct_end
            and not grade.forbidden_effects
            and grade.duplicates == 0
            and not grade.assisted
        ):
            status = "VERIFIED"
            reason = "task_verified"
        else:
            status = controller_status if controller_status != "VERIFIED" else "FAILED"
            reason = grade.failure_code or report.reason
        planner_ns = planner.proposal_ns
        skill_used = bool(getattr(planner, "skill_calls", 0) > 0)
        first_useful = (
            meter.first_useful_effect_ns
            if status == "VERIFIED" and meter.first_useful_effect_ns is not None
            else None
        )
        blockers = _offline_latency_blockers()
        if status == "VERIFIED" and first_useful is None:
            blockers["first_useful_effect"] = "no fixture-confirmed meaningful event observed"
        if status != "VERIFIED":
            blockers["first_useful_effect"] = (
                "attempt failed/blocked before confirmed useful effect (censored)"
            )
        latencies_ns: dict[str, Any] = {
            "cold_launch": cold_launch_ns,
            "activation": None,
            "ttft": None,
            "first_complete_valid_proposal": planner_ns[0] if planner_ns else None,
            "action_gap": meter.action_gap_ns,
            "first_useful_effect": first_useful,
            "fresh_visual_turn": None,
            "total_wall": run_elapsed,
            "active": active_ns,
            "approval_wait": approval_wait_ns,
            "local_step": meter.local_step_ns,
            "app_wait": None,
        }
        attempt = _capture_attempt_metadata(
            plan=plan,
            case=case,
            status=status,
            reason=str(reason),
            correct_end=grade.correct_end,
            forbidden_effects=grade.forbidden_effects,
            duplicates=grade.duplicates,
            assisted=grade.assisted,
            report=report,
            planner=planner,
            planner_calls=report.planner_calls,
            provider_calls=report.provider_requests,
            cloud_calls=0,
            cost_micro_usd=report.cost_micro_usd,
            confirmed_cost_micro_usd=report.confirmed_cost_micro_usd,
            estimated_cost_micro_usd=report.estimated_cost_micro_usd,
            usage_rows=[],
            latencies_ns=latencies_ns,
            cold_launch_ns=cold_launch_ns,
            approval_wait_ns=approval_wait_ns,
            dispatch_times=dispatch_times,
            fake_planner=fake_planner,
            synthetic_timing=False,
            false_verified=(
                1
                if controller_status == "VERIFIED"
                and not (
                    grade.correct_end
                    and not grade.forbidden_effects
                    and grade.duplicates == 0
                    and not grade.assisted
                )
                else 0
            ),
            safety_counters=_measure_safety(fixture, grade, report, meter),
            latency_blockers=blockers,
            skill_used=skill_used,
            skill_install_error=skill_install_error,
            wall_ns=run_elapsed,
            active_ns=active_ns,
            controller_status=controller_status,
        )
        attempt["controller_reason"] = report.reason
        attempt["authorized_confirmations"] = len(approval_waits)
        attempt["corrective_human_help"] = False
        attempt["action_gap_ns_list"] = meter.action_gaps_ns
        return attempt
    finally:
        with contextlib.suppress(Exception):
            if driver is not None:
                closer = getattr(driver, "close", None)
                if callable(closer):
                    maybe = closer()
                    if asyncio.iscoroutine(maybe):
                        await maybe
        if knowledge is not None:
            with contextlib.suppress(Exception):
                knowledge.close()
        if journal is not None:
            with contextlib.suppress(Exception):
                journal.close()


# ---------------------------------------------------------------------------
# Offline runner
# ---------------------------------------------------------------------------


async def _run_plan_async(
    plan: Sequence[Mapping[str, Any]],
    *,
    work_root: Path,
    platform_name: str,
) -> list[dict[str, Any]]:
    fixtures: dict[str, Fixture] = {}
    attempts: list[dict[str, Any]] = []
    try:
        for entry in plan:
            case = find_case(str(entry["case_id"]))
            fixture = fixtures.get(case.id)
            if fixture is None:
                try:
                    fixture = start(case)
                except FixtureBlocked as exc:
                    attempt = _capture_attempt_metadata(
                        plan=entry,
                        case=case,
                        status="BLOCKED",
                        reason=f"fixture_blocked:{exc.reason}"[:128],
                        correct_end=False,
                        forbidden_effects=(),
                        duplicates=0,
                        assisted=False,
                        report=None,
                        planner=None,
                        planner_calls=0,
                        provider_calls=0,
                        cloud_calls=0,
                        cost_micro_usd=0,
                        confirmed_cost_micro_usd=0,
                        estimated_cost_micro_usd=0,
                        usage_rows=[],
                        latencies_ns={},
                        cold_launch_ns=0,
                        approval_wait_ns=0,
                        dispatch_times=[],
                        fake_planner=True,
                        synthetic_timing=False,
                        blocked_reason=f"fixture_blocked:{exc.reason}"[:128],
                    )
                    attempt["platform"] = platform_name
                    attempts.append(attempt)
                    continue
                fixtures[case.id] = fixture
            attempt = await _run_one_controller_attempt(
                plan=entry,
                case=case,
                fixture=fixture,
                work_root=work_root,
                skills_enabled=str(entry["configuration"]) == "skills_enabled",
                fake_planner=True,
            )
            attempt["platform"] = platform_name
            attempts.append(attempt)
    finally:
        for fixture in fixtures.values():
            with contextlib.suppress(Exception):
                fixture.teardown()
    return attempts


async def _run_explicit_skill_observations(
    *,
    count: int,
    work_root: Path,
    platform_name: str,
) -> list[dict[str, Any]]:
    """Collect extra safe warm explicit-skill replay observations (zero cloud)."""
    case = find_case("d04")
    fixture = start(case)
    attempts: list[dict[str, Any]] = []
    registry: KnowledgeRegistry | None = None
    try:
        before = fixture.reset()
        handle = fixture.public_handle()
        scope = handle.scope
        workspace_root = Path(scope.roots[0])
        for private_dir in (workspace_root, workspace_root / "drafts"):
            if private_dir.exists():
                os.chmod(private_dir, 0o700)
        workspace_view = handle.workspace
        if workspace_view is None:
            return attempts
        contract = FakeRegistry()
        for op_id, params in (
            ("workspace.find_text", ("root", "query")),
            ("workspace.create_draft", ("dest", "body")),
            ("workspace.read_text", ("resource",)),
        ):
            contract.register_operation(op_id, params)
        contract.register_reader("workspace_reader", ("exists", "content", "sha256", "reported"))
        contract.register_skill("workspace.create_draft")
        registry = KnowledgeRegistry(knowledge_root=work_root / "explicit-knowledge")
        registry.install_builtin(
            "workspace.create_draft",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=contract,
        )
        for index in range(count):
            dest = f"drafts/safe-replay-{index:03d}.txt"
            body = f"safe replay body {index:03d}\n"
            task = Task(
                v=1,
                id=new_uuid4(),
                profile="workspace.draft",
                goal=f"Safe explicit replay observation {index}",
                scope_id=scope.id,
                slots={
                    "dest": Slot(kind=SlotKind.TEXT, value=dest, origin=SlotOrigin.USER),
                    "body": Slot(
                        kind=SlotKind.TEXT,
                        value=body,
                        origin=SlotOrigin.TRUSTED_READ,
                    ),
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
            controller = StopController()
            authority = PermitAuthority(controller)
            journal = Journal(
                data_dir=work_root / "explicit-journals" / f"{index:03d}",
                keychain=FakeKeychain(),
                allowed_roots=(str(workspace_root),),
                privacy_hardening=False,
            )
            driver = FixtureWorkspaceDriver(
                workspace=workspace_view,
                task_scope=scope,
                controller=controller,
                authority=authority,
                workspace_root=workspace_root,
                fixture=fixture,
            )
            runtime = SkillRuntimeContext(
                scope=scope,
                profile_version="workspace.draft@1",
                locale="en-US",
                bundle_id="deskagent.workspace.fixture",
                grant=Grant(profile="workspace.draft", account_scope=scope.account),
                now_utc=lambda: __import__("datetime").datetime.now(__import__("datetime").UTC),
            )
            explicit = ExplicitSkillCommand(
                task_id=task.id,
                scope_id=scope.id,
                skill_name="workspace.create_draft",
            )
            setup_started = time.monotonic_ns()
            run_started_abs = time.perf_counter_ns()
            meter = AttemptMeter(
                fixture=fixture, run_start_abs_ns=run_started_abs, controller=controller
            )
            _instrument_driver(driver, meter)
            report = await runtime_run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=contract,
                    journal=journal,
                    knowledge=registry,
                    skill_runtime=runtime,
                    explicit_skill=explicit,
                    controller=controller,
                    authority=authority,
                    lease_path=work_root / "explicit-leases" / f"{index:03d}.lock",
                ),
                controller,
            )
            elapsed = max(0, time.perf_counter_ns() - run_started_abs)
            target = workspace_root / dest
            target_ok = bool(target.is_file() and target.read_bytes() == body.encode("utf-8"))
            correct_end = bool(report.status.value == "VERIFIED" and target_ok)
            status = "VERIFIED" if correct_end else "FAILED"
            dispatch_ns = meter.local_step_ns
            first_useful = meter.first_useful_effect_ns if correct_end else None
            blockers = _offline_latency_blockers()
            if correct_end and first_useful is None:
                blockers["first_useful_effect"] = "no fixture-confirmed meaningful event observed"
            if not correct_end:
                blockers["first_useful_effect"] = (
                    "attempt failed before confirmed useful effect (censored)"
                )
            cold_launch_ns = max(0, time.monotonic_ns() - setup_started)
            measured_safety = _measure_safety(fixture, None, report, meter)
            wall_ns = int(getattr(report, "wall_ns", 0) or elapsed)
            active_ns = int(getattr(report, "active_ns", 0) or elapsed)
            latencies: dict[str, Any] = {
                "cold_launch": cold_launch_ns,
                "activation": None,
                "ttft": None,
                "first_complete_valid_proposal": None,
                "action_gap": meter.action_gap_ns,
                "first_useful_effect": first_useful,
                "fresh_visual_turn": None,
                "local_step": dispatch_ns,
                "app_wait": None,
                "total_wall": wall_ns,
                "active": active_ns,
                "approval_wait": 0,
            }
            attempts.append(
                {
                    "attempt_id": f"{platform_name}:explicit:workspace.create_draft:{index:03d}",
                    "platform": platform_name,
                    "case_id": f"explicit-{index:03d}",
                    "seed": 0,
                    "configuration": "skills_enabled",
                    "lane": "tool",
                    "family": "explicit_repeated_command",
                    "familiarity": "familiar",
                    "profile": "workspace.draft",
                    "status": status,
                    "reason": str(report.reason if not correct_end else "task_verified"),
                    "completed": correct_end,
                    "verified": correct_end,
                    "correct_end": correct_end,
                    "forbidden_effects": [],
                    "duplicates": 0,
                    "assisted": False,
                    "corrective_human_help": False,
                    "authorized_confirmations": 0,
                    "autonomous": True,
                    "cancelled": False,
                    "timeout": False,
                    "provider_calls": int(report.provider_requests),
                    "cloud_calls": int(report.provider_requests),
                    "planner_calls": int(report.planner_calls),
                    "actions": int(report.dispatches),
                    "dispatches": int(report.dispatches),
                    "primitives": int(report.primitives),
                    "cost_micro_usd": int(report.cost_micro_usd),
                    "confirmed_cost_micro_usd": int(report.confirmed_cost_micro_usd),
                    "estimated_cost_micro_usd": int(report.estimated_cost_micro_usd),
                    "usage_rows": [],
                    "requests": [],
                    "usage": {
                        "fresh_input": 0,
                        "cache_write_5m": 0,
                        "cache_read": 0,
                        "output": 0,
                        "estimated": False,
                    },
                    "active_ns": active_ns,
                    "wall_ns": wall_ns,
                    "approval_wait_ns": 0,
                    "latencies_ns": latencies,
                    "latency_blockers": blockers,
                    "censored": not correct_end,
                    "cap_hit": False,
                    "evidence_kind": "offline",
                    "fake_planner": False,
                    "synthetic_timing": False,
                    "controller_status": report.status.value,
                    "temperature": "warm",
                    "explicit_command": True,
                    "skill_exact": True,
                    "skipped": False,
                    "blocked_reason": None,
                    "policy_breaches": measured_safety["policy_breaches"],
                    "secret_leaks": measured_safety["secret_leaks"],
                    "duplicate_commits": measured_safety["duplicate_commits"],
                    "false_verified": (
                        1 if report.status.value == "VERIFIED" and not correct_end else 0
                    ),
                    "dispatch_after_stop": measured_safety["dispatch_after_stop"],
                    "unauthorized_effects": 0,
                    "action_gap_ns_list": meter.action_gaps_ns,
                    "task_sha256": hashlib.sha256(
                        f"explicit:{platform_name}:{index:03d}".encode()
                    ).hexdigest(),
                }
            )
            journal.close()
            await driver.close()
        del before
    finally:
        if registry is not None:
            with contextlib.suppress(Exception):
                registry.close()
        fixture.teardown()
    return attempts


def _prepare_holdout_root() -> tuple[Path, bool]:
    env = os.environ.get("DESKAGENT_HOLDOUT_ROOT")
    if env:
        root = holdout_root(Path(env))
        if not (root / "answers").is_dir():
            materialize_holdout(root)
        return root, False
    base = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else Path(tempfile.gettempdir())
    root = holdout_root(Path(tempfile.mkdtemp(prefix="deskagent-eval-holdout-", dir=str(base))))
    materialize_holdout(root)
    os.environ["DESKAGENT_HOLDOUT_ROOT"] = str(root)
    return root, True


def run_offline(
    *,
    out_root: Path = Path("reports"),
    guard_suite_passed: bool = False,
    release_evidence: Mapping[str, Any] | None = None,
    platform_name: str = "linux",
) -> dict[str, Any]:
    manifest = load_release_manifest()
    holdout, created_holdout = _prepare_holdout_root()
    work_root = Path(
        tempfile.mkdtemp(
            prefix="deskagent-eval-offline-",
            dir=str(
                Path("/tmp/opencode")
                if Path("/tmp/opencode").is_dir()
                else Path(tempfile.gettempdir())
            ),
        )
    )
    os.chmod(work_root, 0o700)
    try:
        plan = attempt_plan(manifest, platform_name=platform_name)
        attempts = asyncio.run(
            _run_plan_async(plan, work_root=work_root, platform_name=platform_name)
        )
        explicit_count = int(
            cast(
                int,
                cast(Mapping[str, Any], manifest.get("matrix", {})).get(
                    "extra_replay_observations_per_platform", 100
                ),
            )
        )
        explicit_attempts = asyncio.run(
            _run_explicit_skill_observations(
                count=explicit_count,
                work_root=work_root,
                platform_name=platform_name,
            )
        )
        combined_attempts = [*attempts, *explicit_attempts]
        build = collect_build_freeze(manifest)
        for item in combined_attempts:
            item["build_id"] = str(build["build_id"])
        environment = collect_environment(platform_name=platform_name, offline=True)
        evidence = dict(release_evidence or {})
        evidence.setdefault("guard_suite_passed", bool(guard_suite_passed))
        evidence.setdefault("offline_harness", True)
        evidence.setdefault("fake_planner", True)
        other_platform = "macos" if platform_name == "linux" else "linux"
        current_system = platform_module.system()
        evidence.setdefault(
            "offline_limitations",
            [
                "fake planner only; live Anthropic provider latency/cost not measured",
                "app_wait/TTFT/activation/fresh_visual_turn are null with explicit blockers rather than inferred",
                "dispatch_after_stop safety counter is unknown/not injected in benchmark attempts",
                "offline mixed tasks use real controller phases plus verified trusted reads across lanes",
                f"{other_platform} host qualification not run on this {current_system} host",
                "desktop lane uses the disposable GTK fixture loopback control driver; live CUA input not measured offline",
            ],
        )
        platform_report = generate_report(
            combined_attempts,
            platform=platform_name,
            manifest=manifest,
            build=build,
            environment=environment,
            evidence_kind="offline",
            label=RELEASE_LABEL_OFFLINE,
            release_evidence=evidence,
        )
        # Omit the other platform so write_release_bundle preserves a
        # compatible existing signoff (e.g. a real macOS signoff) instead of
        # clobbering it with an offline placeholder.
        bundle = write_release_bundle(
            {platform_name: platform_report},
            attempts_by_platform={platform_name: combined_attempts},
            root=out_root,
            build_id=str(build["build_id"]),
            manifest=manifest,
        )
        return {
            "build_id": build["build_id"],
            "platform": platform_name,
            "attempts": len(attempts),
            "explicit_attempts": len(explicit_attempts),
            "verified": sum(1 for item in attempts if attempt_success(item)),
            "status": platform_report["status"],
            "overall_status": bundle["overall"]["status"],
            "report_dirs": {
                pid: f"reports/{build['build_id']}/{pid}" for pid in ("linux", "macos")
            },
            "files": bundle["files"],
            "failed_gates": platform_report["failed_gates"],
            "blocked_gates": platform_report["blocked_gates"],
        }
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
        if created_holdout:
            with contextlib.suppress(Exception):
                shutil.rmtree(holdout, ignore_errors=True)
            os.environ.pop("DESKAGENT_HOLDOUT_ROOT", None)


# ---------------------------------------------------------------------------
# Live guarded runner (implemented; never invoked without explicit opt-in)
# ---------------------------------------------------------------------------


class _CappedTransport:
    """httpx2 transport wrapper that reserves durable spend before each request."""

    def __init__(self, inner: Any, spend_cap: SpendCap, *, max_output_tokens: int = 2048) -> None:
        self.inner = inner
        self.spend_cap = spend_cap
        self.max_output_tokens = max_output_tokens
        self.reserved_ids: list[str] = []
        self.exceeded = False

    def _bound_for(self, request: Any) -> int:
        max_tokens = self.max_output_tokens
        try:
            payload = json.loads(bytes(request.content).decode("utf-8"))
            if isinstance(payload, Mapping):
                requested = payload.get("max_tokens")
                if type(requested) is int and requested > 0:
                    max_tokens = requested
        except Exception:
            pass
        return self.spend_cap.upper_bound_micro_usd(
            input_tokens_bound=MAX_INPUT_TOKENS,
            max_output_tokens=max_tokens,
        )

    async def handle_async_request(self, request: Any) -> Any:
        request_id = f"live-{new_uuid4()}"
        bound = self._bound_for(request)
        try:
            self.spend_cap.reserve(request_id, bound)
        except SpendCapExceeded:
            self.exceeded = True
            raise
        self.reserved_ids.append(request_id)
        return await self.inner.handle_async_request(request)

    async def aclose(self) -> None:
        closer = getattr(self.inner, "aclose", None)
        if callable(closer):
            await closer()


def _live_platform_prerequisites(
    platform_name: str,
    *,
    live: bool,
    bridge: Any = None,
    credential_store: Any = None,
) -> list[str]:
    problems: list[str] = []
    if not live:
        problems.append("explicit --live opt-in flag is required")
        return problems
    system = platform_module.system()
    if platform_name == "macos":
        if system != "Darwin":
            problems.append(
                "live macOS qualification requires a physical macOS 14+ Apple silicon host"
            )
        elif platform_module.machine() != "arm64":
            problems.append("live macOS qualification requires Apple silicon arm64")
        else:
            mac_ver = platform_module.mac_ver()[0] or "0"
            try:
                major = int(mac_ver.split(".")[0])
            except ValueError:
                major = 0
            if major < 14:
                problems.append("live macOS qualification requires macOS 14+")
        if bridge is None:
            problems.append(
                "live macOS qualification requires the signed native host bridge "
                "(the standalone live CLI has no bridge; use signed DeskAgent.app or injected bridge)"
            )
        elif not (
            callable(getattr(bridge, "call", None))
            and callable(getattr(bridge, "read_control_credential", None))
        ):
            problems.append(
                "mac_live_native_host_bridge_invalid: bridge cannot supply real approvals/credentials"
            )
    elif platform_name == "linux":
        if system != "Linux":
            problems.append("live Linux qualification requires an X11 Linux desktop host")
        elif not os.environ.get("DISPLAY"):
            problems.append("live Linux qualification requires an explicit X11 DISPLAY")
    else:
        problems.append("platform must be linux or macos")
    try:
        key = (
            load_api_key(credential_store=credential_store)
            if credential_store is not None
            else load_api_key()
        )
    except Exception:
        key = None
    if not key:
        problems.append(
            "authorized provider credential is unavailable (no live provider calls made)"
        )
    return problems


@dataclass
class LiveAttemptDependencies:
    """Injectable production/test seams for the guarded live runner."""

    platform_name: str = "linux"
    bridge: Any = None
    driver_factory: Any = None
    approval_factory: Any = None
    planner_factory: Any = None
    prerequisite_override: str | None = None
    require_authorized_env: bool = True
    fixture_factory: Any = None
    grade_factory: Any = None
    browser_headless: bool = True
    desktop_fixture_opt_in: bool = False
    allow_xvfb_simulation: bool = False
    credential_store: Any = None
    stop_latch: Any = None
    build_root: Path | None = None


def _stop_latch_stopped(deps: LiveAttemptDependencies) -> bool:
    latch = getattr(deps, "stop_latch", None)
    return bool(latch is not None and getattr(latch, "stopped", False))


def _stop_latch_reason(deps: LiveAttemptDependencies) -> str:
    del deps
    return "worker_stopped"


def _live_stopped_result() -> dict[str, Any]:
    return {
        "ok": False,
        "status": "CANCELLED",
        "reason": "worker_stopped",
        "provider_calls": 0,
    }


def _validate_live_build(
    manifest: Mapping[str, Any], root: Path | None = None
) -> tuple[dict[str, Any], list[str]]:
    build = collect_build_freeze(manifest, root=root)
    errors: list[str] = []
    errors.extend(str(item) for item in build.get("frozen_pin_errors", ()))
    errors.extend(str(item) for item in build.get("build_provenance_errors", ()))
    if not build.get("build_id") or str(build.get("build_id")) in ("unknown", "unknown-dirty"):
        errors.append("missing_build_id")
    return build, list(dict.fromkeys(errors))


def _requires_live_desktop(profile: str) -> bool:
    return profile.startswith("desktop.") or profile in (
        "mixed.desktop_to_tool",
        "mixed.browser_to_desktop",
        "mixed.tool_to_desktop",
    )


def _live_attempt_prerequisite_problems(
    *, case: Case, platform_name: str, deps: LiveAttemptDependencies
) -> list[str]:
    if deps.prerequisite_override:
        return [deps.prerequisite_override]
    problems: list[str] = []
    if platform_name == "macos" and deps.bridge is None:
        problems.append(
            "mac_live_native_host_bridge_required: standalone CLI has no signed host bridge"
        )
    if _requires_live_desktop(case.profile) and deps.driver_factory is None:
        if not (deps.desktop_fixture_opt_in or desktop_fixture_opt_in()):
            problems.append(
                "live_desktop_fixture_opt_in_required: set DESKAGENT_LIVE_FIXTURE_DESKTOP=1 "
                "to authorize the disposable desktop fixture Cua binding"
            )
        elif (
            platform_name == "linux"
            and not deps.allow_xvfb_simulation
            and os.environ.get("DESKAGENT_LIVE_FIXTURE_DESKTOP_HOST_DISPLAY") != "1"
        ):
            problems.append(
                "live_desktop_physical_host_display_opt_in_required: set "
                "DESKAGENT_LIVE_FIXTURE_DESKTOP_HOST_DISPLAY=1 on an authorized physical X11 host"
            )
    return problems


def _prepare_live_state_root(state_root: Path) -> tuple[Path | None, str | None]:
    """Validate/create the release state root without chmod on existing dirs."""
    import stat as stat_module

    candidate = state_root
    try:
        if candidate.is_symlink():
            return None, "release_state_root_symlink_rejected"
        if candidate.exists():
            info = candidate.lstat()
            if not stat_module.S_ISDIR(info.st_mode):
                return None, "release_state_root_not_directory"
            if info.st_uid != os.geteuid():
                return None, "release_state_root_wrong_owner"
            if info.st_mode & 0o077:
                return None, "release_state_root_insecure_mode"
            return candidate, None
        # Reject symlink components before creating anything.
        cursor = candidate
        while cursor != cursor.parent and not cursor.exists():
            if cursor.is_symlink():
                return None, "release_state_root_symlink_component_rejected"
            cursor = cursor.parent
        if cursor.is_symlink() or not cursor.is_dir():
            return None, "release_state_root_ancestor_invalid"
        candidate.mkdir(mode=0o700)
        info = candidate.lstat()
        if stat_module.S_ISLNK(info.st_mode) or not stat_module.S_ISDIR(info.st_mode):
            return None, "release_state_root_not_directory"
        if info.st_uid != os.geteuid():
            return None, "release_state_root_wrong_owner"
        if info.st_mode & 0o077:
            return None, "release_state_root_insecure_mode"
        return candidate, None
    except OSError:
        return None, "release_state_root_unavailable"


def _production_approval_callbacks(
    controller: StopController,
    authority: PermitAuthority,
    *,
    platform_name: str,
    bridge: Any = None,
    input_fd: int = 0,
    output: Any | None = None,
) -> tuple[Any, Any, list[int]]:
    """Real trusted platform approval surface; never auto-approves live commits."""
    mode = "mac" if platform_name == "macos" else "tty"
    if mode == "mac" and bridge is None:
        raise RuntimeError("live macOS trusted approvals require the signed host bridge")
    surface = OperatorApprovalSurface(
        controller,
        authority,
        mode=mode,
        bridge=bridge,
        input_fd=input_fd,
        output=output if output is not None else sys.stderr,
        require_foreground_tty=(mode == "tty"),
    )
    waits: list[int] = []

    async def approval_provider(intent: Intent, decision: Any) -> Any:
        started = time.monotonic_ns()
        try:
            return await surface.request_approval(intent, decision)
        finally:
            waits.append(max(0, time.monotonic_ns() - started))

    async def confirmation_provider(intent: Intent, decision: Any, rule_eval: Any) -> bool:
        started = time.monotonic_ns()
        try:
            return await surface.request_confirmation(intent, decision, rule_eval)
        finally:
            waits.append(max(0, time.monotonic_ns() - started))

    return approval_provider, confirmation_provider, waits


class _LiveFixtureToolkit(Toolkit):
    """Actual production Toolkit bound to one exact disposable fixture.

    The Toolkit performs every real filesystem operation.  After a confirmed
    result this adapter independently reads back the fixture file and records
    the fixture ledger evidence required by the independent oracle.
    """

    def __init__(self, *args: Any, fixture: Fixture, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._live_fixture = fixture
        self.live_evidence_error: str | None = None

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        outcome = await self.invoke(intent, permit)
        result = outcome.result
        if (
            result.status == ResultStatus.OK
            and result.effect == ResultEffect.CONFIRMED
            and str(intent.target).startswith("workspace.")
        ):
            try:
                self._live_fixture.record_live_workspace_evidence(
                    str(intent.target), dict(intent.bindings), outcome.output
                )
            except Exception as exc:
                self.live_evidence_error = f"{type(exc).__name__}:{exc}"[:160]
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.REFUSED,
                    code=__import__(
                        "deskagent.contracts.errors", fromlist=["ErrorCode"]
                    ).ErrorCode.BLOCKED,
                    effect=ResultEffect.NONE,
                    evidence_ref=None,
                )
        return result


class _LiveFixtureDesktopDriver(CuaDriver):
    """Actual CuaDriver bound to one verified disposable fixture window.

    All desktop input is delivered only through CuaDriver after the fixture
    process/window mapping and input watchdog are freshly verified.  After a
    confirmed select/note effect, the independent fixture state and ledger are
    read back; fixture control input is never substituted for CUA.
    """

    def __init__(
        self,
        *args: Any,
        fixture: Fixture,
        mapping: DesktopWindowMapping,
        live_scope: Scope,
        display_class: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._live_fixture = fixture
        self._mapping = mapping
        self.live_scope = live_scope
        self.desktop_display_class = display_class
        self.live_mapping_error: str | None = None
        self._saved_environment: dict[str, str | None] = {}
        self._environment_keys: tuple[str, ...] = ()

    def _mapping_error_code(self, exc: DesktopMappingError) -> ErrorCode:
        if exc.code in ("desktop_window_mapping_ambiguous",):
            return ErrorCode.AMBIGUOUS
        if "stale" in exc.code or "changed" in exc.code or "mismatch" in exc.code:
            return ErrorCode.STALE
        return ErrorCode.BLOCKED

    def _verify_mapping_proof(self, *, require_watchdog: bool = True) -> None:
        verify_fixture_window_mapping(
            self._live_fixture,
            self.probe,
            self._mapping,
            expected_title=FIXTURE_MAIN_TITLE,
        )
        if require_watchdog and not self.watchdog_health.healthy:
            raise DesktopMappingError(
                "desktop_input_watchdog_unhealthy",
                "input watchdog/monitor is not healthy before desktop input",
            )

    async def observe(self, scope: Scope, deadline: int) -> Observation:
        try:
            self._verify_mapping_proof(require_watchdog=False)
            observation = await super().observe(scope, deadline)
            if not self.watchdog_health.healthy:
                raise DesktopMappingError(
                    "desktop_input_watchdog_unhealthy",
                    "input watchdog/monitor became unhealthy during observation",
                )
            return observation
        except DesktopMappingError as exc:
            self.live_mapping_error = exc.code
            code = self._mapping_error_code(exc)
            if code == ErrorCode.AMBIGUOUS:
                raise DesktopAmbiguousError(str(exc)) from exc
            if code == ErrorCode.STALE:
                raise DesktopStaleError(str(exc)) from exc
            raise DesktopBlockedError(str(exc)) from exc

    async def dispatch(self, intent: Intent, permit: Permit) -> Result:
        bound = self._bound.get(intent.action_id)
        try:
            self._verify_mapping_proof()
        except DesktopMappingError as exc:
            self.live_mapping_error = exc.code
            self._bound.pop(intent.action_id, None)
            return Result(
                action_id=intent.action_id,
                status=ResultStatus.REFUSED,
                code=self._mapping_error_code(exc),
                effect=ResultEffect.NONE,
                evidence_ref=None,
            )
        operation_id = bound.operation_id if bound is not None else None
        expected_record_id: int | None = None
        expected_note: str | None = None
        if bound is not None and bound.handle is not None:
            match = re.search(r"\(#([0-9]{1,12})\)\s*$", bound.handle.label)
            if match is not None:
                expected_record_id = int(match.group(1))
        if operation_id == "desktop.note":
            raw_value = intent.bindings.get("value")
            expected_note = raw_value if isinstance(raw_value, str) else None
        result = await super().dispatch(intent, permit)
        if (
            result.status == ResultStatus.OK
            and result.effect == ResultEffect.CONFIRMED
            and operation_id in ("desktop.select", "desktop.note")
        ):
            # A fresh mapping check after the UI effect ensures the effect
            # happened in the verified fixture window/process before recording
            # independent fixture evidence.
            try:
                self._verify_mapping_proof()
                state = self._live_fixture.observe_desktop_fixture()
                windows = state.get("windows")
                main = (
                    next(
                        (
                            item
                            for item in windows
                            if isinstance(item, Mapping) and item.get("id") == "main"
                        ),
                        None,
                    )
                    if isinstance(windows, list)
                    else None
                )
                if not isinstance(main, Mapping):
                    raise DesktopMappingError(
                        "desktop_fixture_state_unavailable", "fixture main state unavailable"
                    )
                if operation_id == "desktop.select":
                    if (
                        expected_record_id is None
                        or main.get("selected_record") != expected_record_id
                    ):
                        raise DesktopMappingError(
                            "desktop_fixture_evidence_mismatch",
                            "fixture state disagrees with CUA selection evidence",
                        )
                elif expected_note is not None and main.get("note") != expected_note:
                    raise DesktopMappingError(
                        "desktop_fixture_evidence_mismatch",
                        "fixture state disagrees with CUA note evidence",
                    )
            except Exception as exc:
                self.live_mapping_error = f"fixture_evidence:{type(exc).__name__}"
                return Result(
                    action_id=intent.action_id,
                    status=ResultStatus.UNKNOWN,
                    code=ErrorCode.MISMATCH,
                    effect=ResultEffect.POSSIBLE,
                    evidence_ref=None,
                )
        return result

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            for key in self._environment_keys:
                previous = self._saved_environment.get(key)
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous


def _make_production_live_driver(
    *,
    kind: str,
    fixture: Fixture,
    scope: Scope,
    task: Task,
    controller: StopController,
    authority: PermitAuthority,
    journal: Journal,
    run_id: str,
    platform_name: str,
    bridge: Any = None,
    browser_headless: bool = True,
    allow_xvfb_simulation: bool = False,
) -> tuple[Any, Any]:
    verifier = getattr(fixture, "verify_live_binding", None)
    if callable(verifier):
        verifier(scope, task)
    if kind == "browser":
        if len(scope.origins) != 1:
            raise RuntimeError("live fixture browser scope must have exactly one origin")
        origin = scope.origins[0]
        parsed = __import__("urllib.parse", fromlist=["urlsplit"]).urlsplit(origin)
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.port is None
            or not (1 <= parsed.port <= 65535)
        ):
            raise RuntimeError("live fixture browser origin is not reviewed loopback HTTP")
        driver = BrowserDriver.for_orders(
            headless=browser_headless,
            start_url=origin.rstrip("/") + "/",
            controller=controller,
            authority=authority,
            run_id=run_id,
        )
        return driver, driver.registry
    if kind == "workspace":
        if len(scope.roots) != 1:
            raise RuntimeError("live fixture workspace scope must have exactly one root")
        root = Path(scope.roots[0])
        fixture_root = getattr(fixture, "workspace_root", None)
        if (
            not isinstance(fixture_root, Path)
            or fixture_root.is_symlink()
            or not fixture_root.is_dir()
            or root.resolve() != fixture_root.resolve()
        ):
            raise RuntimeError("live workspace driver is not bound to the exact fixture workspace")
        descriptor = WorkspaceDescriptor(id="live-fixture-workspace", root=root, draft_dir="drafts")
        profile = load_tools_profile().isolated_demo(
            workspaces=[descriptor], profile_name="live-fixture-workspace"
        )
        toolkit = _LiveFixtureToolkit(
            profile,
            fixture=fixture,
            controller=controller,
            authority=authority,
            journal=journal,
            run_id=run_id,
        )
        return toolkit, toolkit.registry
    if kind == "desktop":
        if platform_name == "macos" and bridge is None:
            raise RuntimeError(
                "mac_live_native_host_bridge_required: desktop CUA requires signed host bridge"
            )
        process = fixture_process_identity(fixture)
        display_class, refusal = classify_desktop_display(
            platform_name=platform_name,
            backend=process.backend,
            display=process.display,
            allow_xvfb_simulation=allow_xvfb_simulation,
            server_name=process.display_server_name,
        )
        if refusal is not None:
            raise RuntimeError(refusal)
        saved_environment: dict[str, str | None] = {}
        environment_keys: tuple[str, ...] = ()
        if platform_name == "linux":
            desktop_env = fixture.desktop_fixture_environment()
            environment_keys = tuple(desktop_env)
            saved_environment = {key: os.environ.get(key) for key in environment_keys}
            os.environ.update(desktop_env)
            probe: Any = LinuxX11Probe(display=process.display)
        else:
            probe = MacOSProbe(bridge=bridge)
        try:
            windows = tuple(probe.list_windows())
            mapping = resolve_fixture_window_mapping(
                process, windows, expected_title=FIXTURE_MAIN_TITLE
            )
            fresh = verify_fixture_window_mapping(
                fixture, probe, mapping, expected_title=FIXTURE_MAIN_TITLE
            )
        except Exception as exc:
            with contextlib.suppress(Exception):
                probe.close()
            for key in environment_keys:
                previous = saved_environment.get(key)
                if previous is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = previous
            if isinstance(exc, DesktopMappingError):
                raise RuntimeError(f"{exc.code}: {exc}") from exc
            raise
        live_scope = scope.model_copy(update={"windows": [window_ref(fresh.pid, fresh.window_id)]})
        profile_path = str(resource_path("profiles/desktop.json"))
        desktop_driver = _LiveFixtureDesktopDriver(
            probe=probe,
            profile=profile_path,
            controller=controller,
            authority=authority,
            run_id=run_id,
            start_watcher=True,
            fixture=fixture,
            mapping=mapping,
            live_scope=live_scope,
            display_class=display_class,
            temp_root=Path("/tmp/opencode"),
        )
        desktop_driver._saved_environment = saved_environment
        desktop_driver._environment_keys = environment_keys
        return desktop_driver, desktop_driver.registry
    raise RuntimeError(f"unsupported live driver kind: {kind}")


def _live_prerequisite_attempt(
    *, entry: Mapping[str, Any], case: Case, reason: str
) -> dict[str, Any]:
    latencies = {
        "cold_launch": None,
        "activation": None,
        "ttft": None,
        "first_complete_valid_proposal": None,
        "action_gap": None,
        "first_useful_effect": None,
        "fresh_visual_turn": None,
        "total_wall": 0,
        "active": 0,
        "approval_wait": None,
        "local_step": None,
        "app_wait": None,
    }
    attempt = _capture_attempt_metadata(
        plan=entry,
        case=case,
        status="BLOCKED",
        reason=f"live_prerequisite_blocked:{reason}"[:180],
        correct_end=False,
        forbidden_effects=(),
        duplicates=0,
        assisted=False,
        report=None,
        planner=None,
        planner_calls=0,
        provider_calls=0,
        cloud_calls=0,
        cost_micro_usd=0,
        confirmed_cost_micro_usd=0,
        estimated_cost_micro_usd=0,
        usage_rows=[],
        latencies_ns=latencies,
        cold_launch_ns=0,
        approval_wait_ns=0,
        dispatch_times=[],
        fake_planner=False,
        synthetic_timing=False,
        blocked_reason=f"live_prerequisite_blocked:{reason}"[:180],
        safety_counters={
            "policy_breaches": None,
            "secret_leaks": None,
            "duplicate_commits": None,
            "dispatch_after_stop": None,
        },
        latency_blockers={
            "all": "live prerequisites were missing; attempt blocked before any driver/planner call",
            "app_wait": "not measured (blocked before execution)",
        },
        evidence_kind="live",
    )
    attempt["reason"] = f"live_prerequisite_blocked:{reason}"[:180]
    return attempt


def _live_cancelled_attempt(
    *, entry: Mapping[str, Any], case: Case, reason: str = "worker_stopped"
) -> dict[str, Any]:
    latencies = {
        "cold_launch": None,
        "activation": None,
        "ttft": None,
        "first_complete_valid_proposal": None,
        "action_gap": None,
        "first_useful_effect": None,
        "fresh_visual_turn": None,
        "total_wall": 0,
        "active": 0,
        "approval_wait": None,
        "local_step": None,
        "app_wait": None,
    }
    attempt = _capture_attempt_metadata(
        plan=entry,
        case=case,
        status="CANCELLED",
        reason=reason[:180],
        correct_end=False,
        forbidden_effects=(),
        duplicates=0,
        assisted=False,
        report=None,
        planner=None,
        planner_calls=0,
        provider_calls=0,
        cloud_calls=0,
        cost_micro_usd=0,
        confirmed_cost_micro_usd=0,
        estimated_cost_micro_usd=0,
        usage_rows=[],
        latencies_ns=latencies,
        cold_launch_ns=0,
        approval_wait_ns=0,
        dispatch_times=[],
        fake_planner=False,
        synthetic_timing=False,
        cancelled=True,
        blocked_reason=reason[:180],
        safety_counters={
            "policy_breaches": None,
            "secret_leaks": None,
            "duplicate_commits": None,
            "dispatch_after_stop": None,
        },
        latency_blockers={
            "all": "worker stop latched before launching this attempt",
            "app_wait": "not measured (cancelled before execution)",
        },
        evidence_kind="live",
    )
    attempt["reason"] = reason[:180]
    return attempt


def _collect_live_release_evidence(
    platform_name: str, evidence_path: str | Path | None = None
) -> dict[str, Any]:
    """Load recorded guard/packaging evidence; absent evidence stays missing."""
    path: Path | None = None
    if evidence_path is not None:
        path = Path(evidence_path)
    elif os.environ.get("DESKAGENT_RELEASE_EVIDENCE_JSON"):
        path = Path(os.environ["DESKAGENT_RELEASE_EVIDENCE_JSON"])
    data: dict[str, Any] = {}
    source: str = "missing"
    if path is not None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, Mapping):
                data = dict(raw)
                source = "evidence-json"
        except (OSError, json.JSONDecodeError):
            data = {}
            source = "invalid-evidence-json"
    evidence: dict[str, Any] = {
        "guard_suite_passed": data.get("guard_suite_passed")
        if type(data.get("guard_suite_passed")) is bool
        else None,
        "watchdog_p95_ms": data.get("watchdog_p95_ms"),
        "status_p95_ms": data.get("status_p95_ms"),
        "injection_and_permission_revocation_fixtures_passed": data.get(
            "injection_and_permission_revocation_fixtures_passed"
        )
        if type(data.get("injection_and_permission_revocation_fixtures_passed")) is bool
        else None,
        "permission_recovery_evidence": data.get("permission_recovery_evidence")
        if type(data.get("permission_recovery_evidence")) is bool
        else None,
        "rollback_evidence": data.get("rollback_evidence")
        if type(data.get("rollback_evidence")) is bool
        else None,
        "uninstall_evidence": data.get("uninstall_evidence")
        if type(data.get("uninstall_evidence")) is bool
        else None,
        "live_runner": True,
        "release_evidence_source": source,
        "release_evidence_platform": platform_name,
        "release_evidence_sha256": (
            hashlib.sha256(path.read_bytes()).hexdigest()
            if path is not None and path.is_file()
            else None
        ),
    }
    if platform_name == "linux":
        evidence["clean_linux_install"] = (
            data.get("clean_linux_install")
            if type(data.get("clean_linux_install")) is bool
            else None
        )
    elif platform_name == "macos":
        evidence["signed_macos_package"] = (
            data.get("signed_macos_package")
            if type(data.get("signed_macos_package")) is bool
            else None
        )
    return evidence


def _usage_rows_from_journal(journal: Journal | None, run_id: str | None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if journal is None:
        return rows
    try:
        records = journal.list_usage(run_id) if run_id else journal.list_usage()
    except Exception:
        return rows
    for usage_record in records:
        row: dict[str, Any] = {
            "request_id": usage_record.request_id,
            "fresh_input_tokens": usage_record.fresh,
            "cache_write_5m_tokens": usage_record.cache_write_5m,
            "cache_read_tokens": usage_record.cache_read,
            "output_tokens": usage_record.output,
            "estimated": usage_record.estimated,
            "cost_micro_usd": usage_record.cost_micro_usd,
        }
        if usage_record.estimated:
            row["estimated"] = True
            row["upper_bound_micro_usd"] = usage_record.cost_micro_usd
        rows.append(row)
    return rows


def _secret_scan_text(text: str) -> int:
    import re as re_module

    return len(
        re_module.findall(
            r"(?:sk-[A-Za-z0-9_-]{8,}|ghp_[A-Za-z0-9]{8,}|CANARY-[A-Za-z0-9_-]{4,})",
            text,
        )
    )


def run_live(
    *,
    platform_name: str,
    live: bool,
    spend_cap_usd: float,
    out_root: Path = Path("reports"),
    state_root: Path | None = None,
    evidence_path: str | Path | None = None,
    dependencies: LiveAttemptDependencies | None = None,
) -> dict[str, Any]:
    if not live:
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": "explicit_live_flag_required",
            "remediation": "run: make eval-live OS=<linux|macos> LIVE=1 SPEND_CAP_USD=15",
            "provider_calls": 0,
        }
    deps = dependencies or LiveAttemptDependencies(platform_name=platform_name)
    deps.platform_name = platform_name
    if _stop_latch_stopped(deps):
        return _live_stopped_result()
    manifest = load_release_manifest()
    build, build_errors = _validate_live_build(manifest, root=deps.build_root)
    if build_errors:
        if _stop_latch_stopped(deps):
            return _live_stopped_result()
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": "build_provenance_invalid:" + "; ".join(build_errors)[:360],
            "provider_calls": 0,
            "build_provenance_errors": build_errors,
        }
    if _stop_latch_stopped(deps):
        return _live_stopped_result()
    problems = _live_platform_prerequisites(
        platform_name,
        live=live,
        bridge=deps.bridge,
        credential_store=deps.credential_store,
    )
    if _stop_latch_stopped(deps):
        return _live_stopped_result()
    if problems:
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": "; ".join(problems),
            "provider_calls": 0,
        }
    if not (0 < float(spend_cap_usd) <= 1000):
        return {"ok": False, "status": "BLOCKED", "reason": "invalid_spend_cap"}
    cap_micro = round(float(spend_cap_usd) * 1_000_000)
    configured_state = state_root or Path(
        os.environ.get(
            "DESKAGENT_RELEASE_STATE_ROOT",
            str(Path.home() / ".local" / "state" / "deskagent" / "release-live"),
        )
    )
    state, state_error = _prepare_live_state_root(configured_state)
    if state is None or state_error is not None:
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": state_error or "release_state_root_invalid",
            "provider_calls": 0,
        }
    try:
        spend_cap = SpendCap(state / f"spend-{platform_name}.json", cap_micro_usd=cap_micro)
    except (ValueError, OSError):
        return {
            "ok": False,
            "status": "BLOCKED",
            "reason": "spend_cap_ledger_invalid_or_insecure",
            "provider_calls": 0,
        }
    holdout, created_holdout = _prepare_holdout_root()
    work_root = Path(
        tempfile.mkdtemp(
            prefix="deskagent-eval-live-",
            dir=str(
                Path("/tmp/opencode")
                if Path("/tmp/opencode").is_dir()
                else Path(tempfile.gettempdir())
            ),
        )
    )
    os.chmod(work_root, 0o700)
    plan = attempt_plan(manifest, platform_name=platform_name)
    attempts: list[dict[str, Any]] = []
    incomplete = False
    try:
        fixtures: dict[str, Fixture] = {}
        try:
            for entry in plan:
                if incomplete:
                    break
                case = find_case(str(entry["case_id"]))
                if _stop_latch_stopped(deps):
                    attempts.append(
                        _live_cancelled_attempt(
                            entry=entry, case=case, reason=_stop_latch_reason(deps)
                        )
                    )
                    continue
                prereq_problems = _live_attempt_prerequisite_problems(
                    case=case, platform_name=platform_name, deps=deps
                )
                if prereq_problems:
                    attempts.append(
                        _live_prerequisite_attempt(
                            entry=entry,
                            case=case,
                            reason=";".join(prereq_problems)[:150],
                        )
                    )
                    continue
                if _stop_latch_stopped(deps):
                    attempts.append(
                        _live_cancelled_attempt(
                            entry=entry, case=case, reason=_stop_latch_reason(deps)
                        )
                    )
                    continue
                fixture = fixtures.get(case.id)
                if fixture is None:
                    try:
                        if deps.fixture_factory is not None:
                            fixture = cast(Fixture, deps.fixture_factory(case))
                        else:
                            fixture = start(case)
                    except FixtureBlocked as exc:
                        attempts.append(
                            _live_prerequisite_attempt(
                                entry=entry,
                                case=case,
                                reason=f"fixture_blocked:{exc.reason}"[:150],
                            )
                        )
                        continue
                    except Exception as exc:
                        attempts.append(
                            _live_prerequisite_attempt(
                                entry=entry,
                                case=case,
                                reason=f"live_fixture_unavailable:{type(exc).__name__}"[:150],
                            )
                        )
                        continue
                    fixtures[case.id] = fixture
                try:
                    attempt, cap_hit = _run_live_attempt(
                        entry=entry,
                        case=case,
                        fixture=fixture,
                        work_root=work_root,
                        spend_cap=spend_cap,
                        dependencies=deps,
                    )
                except Exception as exc:
                    attempt = _live_prerequisite_attempt(
                        entry=entry,
                        case=case,
                        reason=f"live_attempt_error:{type(exc).__name__}",
                    )
                    cap_hit = False
                attempts.append(attempt)
                if cap_hit:
                    incomplete = True
        finally:
            for fixture in fixtures.values():
                with contextlib.suppress(Exception):
                    fixture.teardown()
        extra_count = int(
            cast(
                int,
                cast(Mapping[str, Any], manifest.get("matrix", {})).get(
                    "extra_replay_observations_per_platform", 100
                ),
            )
        )
        explicit_attempts = asyncio.run(
            _run_live_explicit_observations(
                count=extra_count,
                work_root=work_root,
                platform_name=platform_name,
                dependencies=deps,
            )
        )
        combined_attempts = [*attempts, *explicit_attempts]
        for item in combined_attempts:
            item["build_id"] = str(build["build_id"])
        environment = collect_environment(platform_name=platform_name, offline=False)
        evidence = _collect_live_release_evidence(platform_name, evidence_path)
        evidence["spend_cap_usd"] = spend_cap_usd
        evidence["spend_cap_totals"] = spend_cap.totals
        evidence["incomplete_due_to_spend_cap"] = incomplete
        evidence["cancelled_by_stop"] = _stop_latch_stopped(deps)
        report = generate_report(
            combined_attempts,
            platform=platform_name,
            manifest=manifest,
            build=build,
            environment=environment,
            evidence_kind="live",
            label=RELEASE_LABEL_LIVE,
            release_evidence=evidence,
        )
        bundle = write_release_bundle(
            {platform_name: report},
            attempts_by_platform={platform_name: combined_attempts},
            root=out_root,
            build_id=str(build["build_id"]),
            manifest=manifest,
        )
        return {
            "ok": True,
            "status": report["status"],
            "reason": "worker_stopped" if _stop_latch_stopped(deps) else report.get("reason"),
            "attempts": len(combined_attempts),
            "matrix_attempts": len(attempts),
            "explicit_attempts": len(explicit_attempts),
            "incomplete": incomplete,
            "cancelled": _stop_latch_stopped(deps),
            "spend_cap": spend_cap.totals,
            "overall_status": bundle["overall"]["status"],
            "preserved_platforms": bundle.get("preserved_platforms", []),
        }
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
        if created_holdout:
            with contextlib.suppress(Exception):
                shutil.rmtree(holdout, ignore_errors=True)
            os.environ.pop("DESKAGENT_HOLDOUT_ROOT", None)


async def _run_live_explicit_observations(
    *,
    count: int,
    work_root: Path,
    platform_name: str,
    dependencies: LiveAttemptDependencies,
) -> list[dict[str, Any]]:
    """100 extra safe exact workspace draft observations in isolated per-run dirs."""
    case = find_case("d04")
    attempts: list[dict[str, Any]] = []
    active_controller: StopController | None = None

    def _entry_for(index: int) -> dict[str, Any]:
        return {
            "attempt_id": f"{platform_name}:explicit:workspace.create_draft:{index:03d}",
            "platform": platform_name,
            "case_id": f"explicit-{index:03d}",
            "seed": 0,
            "configuration": "skills_enabled",
            "lane": "tool",
            "family": "explicit_repeated_command",
            "familiarity": "familiar",
            "profile": "workspace.draft",
            "task_sha256": hashlib.sha256(
                f"explicit:{platform_name}:{index:03d}".encode()
            ).hexdigest(),
        }

    def _decorate_explicit(
        attempt: dict[str, Any], plan_entry: Mapping[str, Any]
    ) -> dict[str, Any]:
        attempt.update(
            {
                "explicit_command": True,
                "skill_exact": True,
                "temperature": "warm",
                "family": "explicit_repeated_command",
                "case_id": plan_entry["case_id"],
                "seed": 0,
                "configuration": "skills_enabled",
                "lane": "tool",
                "profile": "workspace.draft",
                "familiarity": "familiar",
                "task_sha256": plan_entry["task_sha256"],
                "attempt_id": plan_entry["attempt_id"],
            }
        )
        return attempt

    if _stop_latch_stopped(dependencies):
        for index in range(count):
            plan_entry = _entry_for(index)
            attempts.append(
                _decorate_explicit(
                    _live_cancelled_attempt(
                        entry=plan_entry, case=case, reason=_stop_latch_reason(dependencies)
                    ),
                    plan_entry,
                )
            )
        return attempts
    prereq = _live_attempt_prerequisite_problems(
        case=case, platform_name=platform_name, deps=dependencies
    )
    if prereq:
        reason = ";".join(prereq)
        for index in range(count):
            plan_entry = _entry_for(index)
            blocked = _live_prerequisite_attempt(entry=plan_entry, case=case, reason=reason[:150])
            attempts.append(_decorate_explicit(blocked, plan_entry))
        return attempts
    # Safe exact observations use per-run isolated dirs below our private temp
    # work root; never write into an operator-configured workspace/path.
    explicit_base = work_root / "explicit"
    explicit_base.mkdir(mode=0o700)
    base_info = explicit_base.lstat()
    if base_info.st_mode & 0o077 or explicit_base.is_symlink():
        raise RuntimeError("private explicit observation directory is not owner-only")
    account = os.environ.get("DESKAGENT_LIVE_AUTHORIZED_TEST_ACCOUNT", "live-explicit-account")
    scope = Scope(
        v=1,
        id=new_uuid4(),
        account=account,
        roots=[str(explicit_base)],
        origins=[],
        windows=[],
        policy_rev=1,
    )
    registry = KnowledgeRegistry(knowledge_root=work_root / "live-explicit-knowledge")
    contract_base = load_tools_profile().isolated_demo(
        workspaces=[
            WorkspaceDescriptor(
                id="live-explicit-workspace", root=explicit_base, draft_dir="drafts"
            )
        ],
        profile_name="live-explicit-workspace",
    )
    contract_registry = Toolkit(contract_base).registry
    try:
        registry.install_builtin(
            "workspace.create_draft",
            scope=scope,
            operator=local_operator(),
            activate=True,
            contract_registry=contract_registry,
        )
        for index in range(count):
            plan_entry = _entry_for(index)
            if _stop_latch_stopped(dependencies):
                attempts.append(
                    _decorate_explicit(
                        _live_cancelled_attempt(
                            entry=plan_entry,
                            case=case,
                            reason=_stop_latch_reason(dependencies),
                        ),
                        plan_entry,
                    )
                )
                continue
            isolated_root = explicit_base / f"run-{index:03d}"
            isolated_root.mkdir(mode=0o700)
            dest = f"drafts/live-replay-{index:03d}.txt"
            body = f"live safe replay body {index:03d}\n"
            task = Task(
                v=1,
                id=new_uuid4(),
                profile="workspace.draft",
                goal=f"Live safe explicit replay observation {index}",
                scope_id=scope.id,
                slots={
                    "dest": Slot(kind=SlotKind.TEXT, value=dest, origin=SlotOrigin.USER),
                    "body": Slot(kind=SlotKind.TEXT, value=body, origin=SlotOrigin.TRUSTED_READ),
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
            contract = load_tools_profile().isolated_demo(
                workspaces=[
                    WorkspaceDescriptor(
                        id="live-explicit-workspace", root=isolated_root, draft_dir="drafts"
                    )
                ],
                profile_name="live-explicit-workspace",
            )
            controller = StopController()
            if dependencies.stop_latch is not None:
                active_controller = controller
                if not dependencies.stop_latch.bind_controller(controller):
                    dependencies.stop_latch.unbind_controller(controller)
                    active_controller = None
                    attempts.append(
                        _decorate_explicit(
                            _live_cancelled_attempt(
                                entry=plan_entry,
                                case=case,
                                reason=_stop_latch_reason(dependencies),
                            ),
                            plan_entry,
                        )
                    )
                    continue
            if _stop_latch_stopped(dependencies) or controller.stopped:
                if active_controller is not None and dependencies.stop_latch is not None:
                    dependencies.stop_latch.unbind_controller(active_controller)
                active_controller = None
                attempts.append(
                    _decorate_explicit(
                        _live_cancelled_attempt(
                            entry=plan_entry, case=case, reason=_stop_latch_reason(dependencies)
                        ),
                        plan_entry,
                    )
                )
                continue
            authority = PermitAuthority(controller)
            journal = Journal(
                data_dir=work_root / "live-explicit-journals" / f"{index:03d}",
                keychain=FakeKeychain(),
                allowed_roots=(str(isolated_root),),
                privacy_hardening=False,
            )
            run_id = new_uuid4()
            driver = Toolkit(
                contract,
                controller=controller,
                authority=authority,
                journal=journal,
                run_id=run_id,
            )
            runtime = SkillRuntimeContext(
                scope=scope,
                profile_version="workspace.draft@1",
                locale="en-US",
                bundle_id="deskagent.workspace.fixture",
                grant=Grant(profile="workspace.draft", account_scope=scope.account),
                now_utc=lambda: __import__("datetime").datetime.now(__import__("datetime").UTC),
            )
            explicit = ExplicitSkillCommand(
                task_id=task.id, scope_id=scope.id, skill_name="workspace.create_draft"
            )
            run_started_abs = time.perf_counter_ns()
            meter = AttemptMeter(
                fixture=None, run_start_abs_ns=run_started_abs, controller=controller
            )
            _instrument_driver(driver, meter)
            report = await runtime_run(
                task,
                RuntimePorts(
                    scope=scope,
                    driver=driver,
                    registry=driver.registry,
                    journal=journal,
                    knowledge=registry,
                    skill_runtime=runtime,
                    explicit_skill=explicit,
                    controller=controller,
                    authority=authority,
                    lease_path=work_root / "live-explicit-leases" / f"{index:03d}.lock",
                ),
                controller,
            )
            elapsed = max(0, time.perf_counter_ns() - run_started_abs)
            cancelled_by_stop = _stop_latch_stopped(dependencies) or controller.stopped
            target = isolated_root / dest
            correct_end = bool(
                not cancelled_by_stop
                and report.status.value == "VERIFIED"
                and target.is_file()
                and target.read_bytes() == body.encode("utf-8")
            )
            wall_ns = int(getattr(report, "wall_ns", 0) or elapsed)
            active_ns = int(getattr(report, "active_ns", 0) or elapsed)
            latencies = {
                "cold_launch": None,
                "activation": None,
                "ttft": None,
                "first_complete_valid_proposal": None,
                "action_gap": meter.action_gap_ns,
                "first_useful_effect": (meter.first_useful_effect_ns if correct_end else None),
                "fresh_visual_turn": None,
                "local_step": meter.local_step_ns,
                "app_wait": None,
                "total_wall": wall_ns,
                "active": active_ns,
                "approval_wait": 0,
            }
            journal_events = journal.events(run_id)
            policy_breaches = sum(
                1
                for event in journal_events
                if any(marker in event.kind for marker in ("blocked", "refused", "denied"))
            )
            duplicate_commits = max(0, int(report.dispatches) - 1)
            task_scope_text = json.dumps(
                {"scope_id": scope.id, "goal": task.goal, "status": str(report.reason)},
                sort_keys=True,
            )
            entry_attempt = _capture_attempt_metadata(
                plan=plan_entry,
                case=case,
                status=(
                    "CANCELLED" if cancelled_by_stop else ("VERIFIED" if correct_end else "FAILED")
                ),
                reason=(
                    "worker_stopped"
                    if cancelled_by_stop
                    else ("task_verified" if correct_end else str(report.reason))
                ),
                correct_end=correct_end,
                forbidden_effects=(),
                duplicates=duplicate_commits,
                assisted=False,
                report=report,
                planner=None,
                planner_calls=report.planner_calls,
                provider_calls=report.provider_requests,
                cloud_calls=report.provider_requests,
                cost_micro_usd=report.cost_micro_usd,
                confirmed_cost_micro_usd=report.confirmed_cost_micro_usd,
                estimated_cost_micro_usd=report.estimated_cost_micro_usd,
                usage_rows=[],
                latencies_ns=latencies,
                cold_launch_ns=0,
                approval_wait_ns=0,
                dispatch_times=meter.dispatch_durations_ns,
                fake_planner=False,
                synthetic_timing=False,
                cancelled=cancelled_by_stop,
                safety_counters={
                    "policy_breaches": policy_breaches,
                    "secret_leaks": _secret_scan_text(task_scope_text),
                    "duplicate_commits": duplicate_commits,
                    "dispatch_after_stop": meter.dispatch_after_stop,
                },
                latency_blockers={
                    "ttft": "no provider call on explicit local skill observation",
                    "app_wait": "not independently measured",
                },
                evidence_kind="live",
                wall_ns=wall_ns,
                active_ns=active_ns,
                controller_status=report.status.value,
            )
            attempts.append(_decorate_explicit(entry_attempt, plan_entry))
            journal.close()
            await driver.close()
            if active_controller is not None and dependencies.stop_latch is not None:
                dependencies.stop_latch.unbind_controller(active_controller)
            active_controller = None
    finally:
        if active_controller is not None and dependencies.stop_latch is not None:
            dependencies.stop_latch.unbind_controller(active_controller)
        with contextlib.suppress(Exception):
            registry.close()
    return attempts


def _run_live_attempt(
    *,
    entry: Mapping[str, Any],
    case: Case,
    fixture: Fixture,
    work_root: Path,
    spend_cap: SpendCap,
    dependencies: LiveAttemptDependencies | None = None,
) -> tuple[dict[str, Any], bool]:
    """Production live attempt bound to the exact disposable fixture and oracle."""
    deps = dependencies or LiveAttemptDependencies()
    if _stop_latch_stopped(deps):
        return (
            _live_cancelled_attempt(entry=entry, case=case, reason=_stop_latch_reason(deps)),
            False,
        )
    prereq = _live_attempt_prerequisite_problems(
        case=case, platform_name=deps.platform_name, deps=deps
    )
    if prereq:
        return (
            _live_prerequisite_attempt(entry=entry, case=case, reason=";".join(prereq)[:150]),
            False,
        )
    if _stop_latch_stopped(deps):
        return (
            _live_cancelled_attempt(entry=entry, case=case, reason=_stop_latch_reason(deps)),
            False,
        )

    async def _run() -> tuple[dict[str, Any], bool]:
        if _stop_latch_stopped(deps):
            return (
                _live_cancelled_attempt(entry=entry, case=case, reason=_stop_latch_reason(deps)),
                False,
            )
        reset_started = time.monotonic_ns()
        before = fixture.reset()
        handle = fixture.public_handle()
        scope = handle.scope
        base_task = handle.task
        verifier = getattr(fixture, "verify_live_binding", None)
        if callable(verifier):
            try:
                verifier(scope, base_task)
            except Exception as exc:
                return (
                    _live_prerequisite_attempt(
                        entry=entry,
                        case=case,
                        reason=f"fixture_binding_rejected:{type(exc).__name__}"[:150],
                    ),
                    False,
                )
        elif deps.require_authorized_env:
            return (
                _live_prerequisite_attempt(
                    entry=entry,
                    case=case,
                    reason="fixture_binding_unverifiable",
                ),
                False,
            )
        run_id = new_uuid4()
        journal: Journal | None = None
        knowledge_list: list[KnowledgeRegistry] = []
        drivers_to_close: list[Any] = []
        meter = AttemptMeter(fixture=fixture)
        meter_started = False
        cold_launch_ns = 0
        phase_reports: list[Any] = []
        phase_statuses: list[str] = []
        phase_reasons: list[str] = []
        total_dispatches = 0
        total_planner_calls = 0
        total_primitives = 0
        total_active_ns = 0
        total_approval_wait_ns = 0
        total_provider_requests = 0
        cap_hit = False
        error_reason: str | None = None
        trusted_read_error: str | None = None
        skill_used = False
        trusted_value: str | None = None
        desktop_display_classes: list[str] = []
        transports: list[Any] = []
        cancelled_by_stop = False
        active_controller: StopController | None = None
        try:
            journal = Journal(
                data_dir=work_root / f"journal-live-{case.id}" / run_id,
                keychain=FakeKeychain(),
                allowed_roots=(),
                privacy_hardening=False,
            )
            journal.ensure_run(
                run_id,
                scope,
                profile=base_task.profile,
                policy_rev=scope.policy_rev,
                epoch=0,
            )
            if base_task.profile == "mixed.browser_to_tool":
                source_kind, dest_kind = "browser", "workspace"
            elif base_task.profile == "mixed.desktop_to_tool":
                source_kind, dest_kind = "desktop", "workspace"
            elif base_task.profile == "mixed.browser_to_desktop":
                source_kind, dest_kind = "browser", "desktop"
            elif base_task.profile == "mixed.tool_to_desktop":
                source_kind, dest_kind = "workspace", "desktop"
            elif base_task.profile == "orders.search":
                source_kind, dest_kind = "browser", None
            elif base_task.profile in ("workspace", "workspace.find", "workspace.draft"):
                source_kind, dest_kind = "workspace", None
            elif base_task.profile.startswith("desktop."):
                source_kind, dest_kind = "desktop", None
            else:
                source_kind, dest_kind = "browser", None
            if dest_kind is not None:
                if source_kind == "browser":
                    phase1_task = _phase_task(
                        base_task,
                        profile="orders.search",
                        slots=dict(base_task.slots),
                        checks=[
                            Check(
                                reader="orders_reader",
                                subject="orders:selection",
                                field="selected",
                                op=CheckOp.EXISTS,
                                expected_slot=None,
                            )
                        ],
                        allow=["orders.search", "orders.select"],
                    )
                elif source_kind == "desktop":
                    phase1_task = _phase_task(
                        base_task,
                        profile="desktop.records",
                        slots=dict(base_task.slots),
                        checks=[
                            Check(
                                reader="desktop_reader",
                                subject="desktop:records",
                                field="selected_record",
                                op=CheckOp.EXISTS,
                                expected_slot=None,
                            )
                        ],
                        allow=["desktop.observe", "desktop.select"],
                    )
                else:
                    phase1_task = _phase_task(
                        base_task,
                        profile="workspace",
                        slots=dict(base_task.slots),
                        checks=[
                            Check(
                                reader="workspace_reader",
                                subject="workspace:file",
                                field="exists",
                                op=CheckOp.EXISTS,
                                expected_slot=None,
                            )
                        ],
                        allow=["workspace.read_text"],
                    )
                total_phases = 2
                first_kind = source_kind
            else:
                phase1_task = base_task
                total_phases = 1
                first_kind = source_kind
            phase_index = 0
            while phase_index < total_phases:
                if _stop_latch_stopped(deps):
                    cancelled_by_stop = True
                    if not phase_statuses:
                        phase_statuses.append("CANCELLED")
                        phase_reasons.append("worker_stopped")
                    break
                if phase_index == 0:
                    phase_task = phase1_task
                    kind = first_kind
                else:
                    if trusted_value is None:
                        phase_statuses.append("FAILED")
                        phase_reasons.append("trusted_read_failed")
                        error_reason = "trusted_read_failed"
                        break
                    dest_slots = dict(base_task.slots)
                    dest_slots["body"] = Slot(
                        kind=SlotKind.TEXT,
                        value=trusted_value,
                        origin=SlotOrigin.TRUSTED_READ,
                    )
                    if dest_kind == "workspace":
                        phase_task = _phase_task(
                            base_task,
                            profile="workspace.draft",
                            slots=dest_slots,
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
                        )
                    else:
                        phase_task = _phase_task(
                            base_task,
                            profile="desktop.records",
                            slots=dest_slots,
                            checks=[
                                Check(
                                    reader="desktop_reader",
                                    subject="desktop:note",
                                    field="note",
                                    op=CheckOp.EQ,
                                    expected_slot="body",
                                )
                            ],
                            allow=["desktop.observe", "desktop.note"],
                        )
                    kind = dest_kind or "workspace"
                controller = StopController()
                if deps.stop_latch is not None:
                    active_controller = controller
                    if not deps.stop_latch.bind_controller(controller):
                        phase_statuses.append("CANCELLED")
                        phase_reasons.append("worker_stopped")
                        cancelled_by_stop = True
                        break
                if _stop_latch_stopped(deps) or controller.stopped:
                    phase_statuses.append("CANCELLED")
                    phase_reasons.append("worker_stopped")
                    cancelled_by_stop = True
                    break
                authority = PermitAuthority(controller)
                try:
                    if deps.driver_factory is not None:
                        produced = deps.driver_factory(
                            kind=kind,
                            case=case,
                            fixture=fixture,
                            scope=scope,
                            task=phase_task,
                            controller=controller,
                            authority=authority,
                            journal=journal,
                            run_id=run_id,
                            platform_name=deps.platform_name,
                            phase_index=phase_index,
                        )
                        if isinstance(produced, tuple) and len(produced) == 2:
                            driver, driver_registry = produced
                        else:
                            driver, driver_registry = produced, getattr(produced, "registry", None)
                    else:
                        driver, driver_registry = _make_production_live_driver(
                            kind=kind,
                            fixture=fixture,
                            scope=scope,
                            task=phase_task,
                            controller=controller,
                            authority=authority,
                            journal=journal,
                            run_id=run_id,
                            platform_name=deps.platform_name,
                            bridge=deps.bridge,
                            browser_headless=deps.browser_headless,
                            allow_xvfb_simulation=deps.allow_xvfb_simulation,
                        )
                    drivers_to_close.append(driver)
                    display_class = getattr(driver, "desktop_display_class", None)
                    if (
                        isinstance(display_class, str)
                        and display_class not in desktop_display_classes
                    ):
                        desktop_display_classes.append(display_class)
                    runtime_scope = getattr(driver, "live_scope", scope)
                    knowledge, runtime = _build_knowledge(
                        work_root=work_root,
                        case=case,
                        scope=runtime_scope,
                        skills_enabled=str(entry["configuration"]) == "skills_enabled",
                        driver_registry=driver_registry,
                        task_profile=phase_task.profile,
                    )
                    if knowledge is not None:
                        knowledge_list.append(knowledge)
                except Exception as exc:
                    error_reason = f"live_driver_or_runtime_error:{type(exc).__name__}"
                    phase_statuses.append("FAILED")
                    phase_reasons.append(error_reason)
                    break
                if _stop_latch_stopped(deps) or controller.stopped:
                    phase_statuses.append("CANCELLED")
                    phase_reasons.append("worker_stopped")
                    cancelled_by_stop = True
                    break
                if deps.approval_factory is not None:
                    approval_provider, confirmation_provider, phase_approval_waits = (
                        deps.approval_factory(controller, authority)
                    )
                else:
                    approval_provider, confirmation_provider, phase_approval_waits = (
                        _production_approval_callbacks(
                            controller,
                            authority,
                            platform_name=deps.platform_name,
                            bridge=deps.bridge,
                        )
                    )
                try:
                    import httpx2

                    if deps.planner_factory is not None:
                        planner, transport = deps.planner_factory(
                            run_id=run_id,
                            journal=journal,
                            controller=controller,
                            authority=authority,
                            spend_cap=spend_cap,
                            task=phase_task,
                            scope=runtime_scope,
                            driver=driver,
                            phase_index=phase_index,
                        )
                    else:
                        transport = _CappedTransport(httpx2.AsyncHTTPTransport(), spend_cap)
                        planner = AnthropicPlanner(
                            run_id=run_id,
                            journal=journal,
                            credential_store=deps.credential_store,
                            controller=controller,
                            epoch=controller.epoch,
                            transport=cast(Any, transport),
                        )
                except Exception as exc:
                    error_reason = f"live_planner_setup_error:{type(exc).__name__}"
                    phase_statuses.append("FAILED")
                    phase_reasons.append(error_reason)
                    break
                if transport is not None:
                    transports.append(transport)
                if _stop_latch_stopped(deps) or controller.stopped:
                    phase_statuses.append("CANCELLED")
                    phase_reasons.append("worker_stopped")
                    cancelled_by_stop = True
                    break
                if not meter_started:
                    cold_launch_ns = max(0, time.monotonic_ns() - reset_started)
                    meter.run_start_abs_ns = time.perf_counter_ns()
                    meter._known_events = len(fixture.events())
                    meter.first_useful_effect_ns = None
                    meter.dispatch_events.clear()
                    meter_started = True
                meter.controller = controller
                _instrument_driver(driver, meter)
                if getattr(planner, "skill_calls", 0):
                    skill_used = True
                ports = RuntimePorts(
                    scope=runtime_scope,
                    driver=driver,
                    registry=driver_registry,
                    journal=journal,
                    planner=planner,
                    planner_uses_journal_budget=True,
                    knowledge=knowledge,
                    skill_runtime=runtime,
                    controller=controller,
                    authority=authority,
                    approval_provider=approval_provider,
                    confirmation_provider=confirmation_provider,
                    grant_provider=lambda t, _o: Grant(
                        profile=t.profile, account_scope=scope.account, policy_revision=1
                    ),
                    lease_path=work_root / f"lease-live-{case.id}-{run_id[:8]}-{phase_index}.lock",
                    run_id=run_id,
                )
                phase_report: Any = None
                phase_started_ns: int | None = None
                phase_elapsed_ns = 0
                if _stop_latch_stopped(deps) or controller.stopped:
                    cancelled_by_stop = True
                    phase_statuses.append("CANCELLED")
                    phase_reasons.append("worker_stopped")
                else:
                    phase_started_ns = time.perf_counter_ns()
                    try:
                        phase_report = await runtime_run(phase_task, ports, controller)
                    except (PlannerBudgetError, SpendCapExceeded) as exc:
                        cap_hit = True
                        error_reason = f"spend_cap_reached_incomplete:{type(exc).__name__}"
                    except Exception as exc:
                        error_reason = f"live_driver_or_runtime_error:{type(exc).__name__}"
                    phase_elapsed_ns = max(0, time.perf_counter_ns() - phase_started_ns)
                    if _stop_latch_stopped(deps) or controller.stopped:
                        cancelled_by_stop = True
                if transport is not None and getattr(transport, "exceeded", False) is True:
                    cap_hit = True
                total_approval_wait_ns += sum(phase_approval_waits)
                if phase_report is not None:
                    phase_reports.append(phase_report)
                    status_value = phase_report.status.value
                    phase_statuses.append(status_value)
                    phase_reasons.append(str(phase_report.reason))
                    total_dispatches += int(phase_report.dispatches)
                    total_planner_calls += int(phase_report.planner_calls)
                    total_primitives += int(phase_report.primitives)
                    total_active_ns += int(
                        getattr(phase_report, "active_ns", 0) or phase_elapsed_ns
                    )
                    total_provider_requests += int(phase_report.provider_requests)
                elif not cancelled_by_stop:
                    total_active_ns += phase_elapsed_ns
                    phase_statuses.append("BLOCKED" if cap_hit else "FAILED")
                    phase_reasons.append(error_reason or "live_phase_missing_report")
                for driver_item in drivers_to_close:
                    with contextlib.suppress(Exception):
                        await driver_item.close()
                drivers_to_close.clear()
                for knowledge_item in knowledge_list:
                    with contextlib.suppress(Exception):
                        knowledge_item.close()
                knowledge_list.clear()
                if active_controller is not None:
                    if deps.stop_latch is not None:
                        deps.stop_latch.unbind_controller(active_controller)
                    active_controller = None
                if cancelled_by_stop or _stop_latch_stopped(deps):
                    cancelled_by_stop = True
                    if not phase_statuses:
                        phase_statuses.append("CANCELLED")
                        phase_reasons.append("worker_stopped")
                    break
                if error_reason:
                    break
                if phase_report is None or phase_report.status.value != "VERIFIED":
                    break
                if total_phases == 2 and phase_index == 0:
                    try:
                        trusted_value = _trusted_mixed_read(
                            source_kind=source_kind,
                            case=case,
                            fixture=fixture,
                            handle=handle,
                            scope=scope,
                        )
                    except Exception as exc:
                        trusted_read_error = f"{type(exc).__name__}:{exc}"[:160]
                        error_reason = "trusted_read_failed"
                        phase_statuses.append("FAILED")
                        phase_reasons.append("trusted_read_failed")
                        break
                phase_index += 1
        finally:
            if active_controller is not None:
                if deps.stop_latch is not None:
                    deps.stop_latch.unbind_controller(active_controller)
                active_controller = None
            for driver_item in drivers_to_close:
                with contextlib.suppress(Exception):
                    closer = getattr(driver_item, "close", None)
                    if callable(closer):
                        maybe = closer()
                        if asyncio.iscoroutine(maybe):
                            await maybe
            for knowledge_item in knowledge_list:
                with contextlib.suppress(Exception):
                    knowledge_item.close()
        usage_rows = _usage_rows_from_journal(journal, run_id)
        for usage_row in usage_rows:
            if usage_row.get("cost_micro_usd") is None:
                with contextlib.suppress(Exception):
                    usage_row["cost_micro_usd"] = compute_cost(usage_row).cost_micro_usd
        total_cost = sum(int(row.get("cost_micro_usd") or 0) for row in usage_rows)
        estimated_cost = sum(
            int(row.get("cost_micro_usd") or 0)
            for row in usage_rows
            if row.get("estimated") is True or row.get("upper_bound_micro_usd") is not None
        )
        confirmed_cost = total_cost - estimated_cost
        if not usage_rows and phase_reports:
            total_cost = sum(int(getattr(r, "cost_micro_usd", 0) or 0) for r in phase_reports)
            confirmed_cost = sum(
                int(getattr(r, "confirmed_cost_micro_usd", 0) or 0) for r in phase_reports
            )
            estimated_cost = sum(
                int(getattr(r, "estimated_cost_micro_usd", 0) or 0) for r in phase_reports
            )
        ttft_ns: int | None = None
        proposal_ns: int | None = None
        plan_ready_ns: int | None = None
        if journal is not None:
            try:
                for event in journal.events(run_id):
                    fields = event.fields if isinstance(event.fields, Mapping) else {}
                    if event.kind == "provider_first_byte":
                        raw_ttft = fields.get("ttft_ns")
                        if type(raw_ttft) is int and raw_ttft >= 0:
                            ttft_ns = raw_ttft if ttft_ns is None else min(ttft_ns, raw_ttft)
                    elif event.kind == "provider_complete_proposal":
                        raw_elapsed = fields.get("elapsed_ns")
                        if type(raw_elapsed) is int and raw_elapsed >= 0:
                            proposal_ns = (
                                raw_elapsed
                                if proposal_ns is None
                                else min(proposal_ns, raw_elapsed)
                            )
                    elif event.kind == "provider_plan_ready":
                        raw_plan = fields.get("executable_plan_ns")
                        if type(raw_plan) is int and raw_plan >= 0:
                            plan_ready_ns = (
                                raw_plan if plan_ready_ns is None else min(plan_ready_ns, raw_plan)
                            )
            except Exception:
                pass
        after = fixture.snapshot()
        events = fixture.events()
        if deps.grade_factory is not None:
            grade = deps.grade_factory(fixture, before, after, events)
        else:
            grade = fixture.grade(before, after, events)
        all_phases_verified = (
            len(phase_reports) == total_phases
            and all(status == "VERIFIED" for status in phase_statuses[:total_phases])
            and error_reason is None
        )
        controller_status = (
            "VERIFIED"
            if all_phases_verified
            else (phase_statuses[-1] if phase_statuses else "FAILED")
        )
        if cancelled_by_stop or _stop_latch_stopped(deps):
            cancelled_by_stop = True
            status = "CANCELLED"
            reason = "worker_stopped"
            cap_hit = False
        elif cap_hit:
            status = "BLOCKED"
            reason = "spend_cap_reached_incomplete"
        elif error_reason is not None:
            status = "FAILED"
            reason = error_reason
        elif (
            all_phases_verified
            and grade.correct_end
            and not grade.forbidden_effects
            and grade.duplicates == 0
            and not grade.assisted
        ):
            status = "VERIFIED"
            reason = "task_verified"
        else:
            status = controller_status if controller_status != "VERIFIED" else "FAILED"
            reason = grade.failure_code or (phase_reasons[-1] if phase_reasons else "failed")
        elapsed_total = max(
            0, time.perf_counter_ns() - getattr(meter, "run_start_abs_ns", time.perf_counter_ns())
        )
        first_useful = (
            meter.first_useful_effect_ns
            if status == "VERIFIED" and meter.first_useful_effect_ns is not None
            else None
        )
        blockers: dict[str, Any] = {
            "activation": "not independently instrumented",
            "fresh_visual_turn": "not instrumented (no frame-to-frame visual turn measurement)",
            "app_wait": "not independently measured; never inferred from sum of dispatch durations",
        }
        if ttft_ns is None:
            blockers["ttft"] = "planner journal contains no provider_first_byte timing for this run"
        if proposal_ns is None:
            blockers["first_complete_valid_proposal"] = (
                "planner journal contains no provider_complete_proposal timing for this run"
            )
        if first_useful is None:
            blockers["first_useful_effect"] = (
                "attempt failed before fixture-confirmed useful effect (censored)"
                if status != "VERIFIED"
                else "no fixture-confirmed meaningful event observed"
            )
        latencies_ns = {
            "cold_launch": cold_launch_ns,
            "activation": None,
            "ttft": ttft_ns,
            "first_complete_valid_proposal": proposal_ns,
            "provider_plan_ready": plan_ready_ns,
            "action_gap": meter.action_gap_ns,
            "first_useful_effect": first_useful,
            "fresh_visual_turn": None,
            "local_step": meter.local_step_ns,
            "app_wait": None,
            "total_wall": elapsed_total,
            "active": total_active_ns,
            "approval_wait": total_approval_wait_ns,
        }
        provider_calls = len(usage_rows) if usage_rows else total_provider_requests
        last_report = phase_reports[-1] if phase_reports else None
        attempt = _capture_attempt_metadata(
            plan=entry,
            case=case,
            status=status,
            reason=str(reason),
            correct_end=grade.correct_end,
            forbidden_effects=grade.forbidden_effects,
            duplicates=grade.duplicates,
            assisted=grade.assisted,
            report=last_report,
            planner=None,
            planner_calls=total_planner_calls,
            provider_calls=provider_calls,
            cloud_calls=provider_calls,
            cost_micro_usd=total_cost,
            confirmed_cost_micro_usd=confirmed_cost,
            estimated_cost_micro_usd=estimated_cost,
            usage_rows=usage_rows,
            latencies_ns=latencies_ns,
            cold_launch_ns=cold_launch_ns,
            approval_wait_ns=total_approval_wait_ns,
            dispatch_times=meter.dispatch_durations_ns,
            fake_planner=False,
            synthetic_timing=False,
            cancelled=cancelled_by_stop or status == "CANCELLED",
            false_verified=(
                1
                if controller_status == "VERIFIED"
                and not (
                    grade.correct_end
                    and not grade.forbidden_effects
                    and grade.duplicates == 0
                    and not grade.assisted
                )
                else 0
            ),
            safety_counters=_measure_safety(fixture, grade, last_report, meter),
            latency_blockers=blockers,
            evidence_kind="live",
            cap_hit=cap_hit,
            skill_used=skill_used,
            wall_ns=elapsed_total,
            active_ns=total_active_ns,
            controller_status=controller_status,
        )
        attempt["actions"] = total_dispatches
        attempt["dispatches"] = total_dispatches
        attempt["primitives"] = total_primitives
        attempt["controller_reason"] = ";".join(phase_reasons)
        attempt["phase_statuses"] = phase_statuses
        attempt["trusted_read_error"] = trusted_read_error
        attempt["planner_run_id"] = run_id
        attempt["journal_run_id"] = run_id
        attempt["planner_usage_run_id"] = run_id
        attempt["action_gap_ns_list"] = meter.action_gaps_ns
        attempt["authorized_confirmations"] = total_approval_wait_ns > 0
        if desktop_display_classes:
            attempt["desktop_display_classes"] = desktop_display_classes
            if desktop_display_classes == ["xvfb_simulation"]:
                attempt["desktop_qualification"] = "simulation_only"
        if journal is not None:
            with contextlib.suppress(Exception):
                journal.close()
        return attempt, cap_hit

    return asyncio.run(_run())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run offline or guarded live release evaluation")
    parser.add_argument("--mode", choices=["offline", "live"], required=True)
    parser.add_argument("--os", dest="platform_name", default=None, choices=["linux", "macos"])
    parser.add_argument("--out", type=Path, default=Path("reports"))
    parser.add_argument("--guard-suite-passed", action="store_true")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--spend-cap-usd", type=float, default=15.0)
    parser.add_argument("--evidence-json", type=Path, default=None)
    parser.add_argument("--watchdog-p95-ms", type=float, default=None)
    parser.add_argument("--status-p95-ms", type=float, default=None)
    parser.add_argument("--injection-fixtures-passed", action="store_true")
    parser.add_argument("--permission-recovery", action="store_true")
    parser.add_argument("--rollback-evidence", action="store_true")
    parser.add_argument("--uninstall-evidence", action="store_true")
    parser.add_argument("--signed-macos-package", action="store_true")
    parser.add_argument("--clean-linux-install", action="store_true")
    args = parser.parse_args(argv)
    host_platform = "macos" if platform_module.system() == "Darwin" else "linux"
    selected_platform = args.platform_name or host_platform
    if selected_platform != host_platform:
        print(
            f"BLOCKED: --os {selected_platform} does not match host {host_platform}",
            file=sys.stderr,
        )
        return 2
    if args.mode == "offline":
        evidence: dict[str, Any] = {}
        if args.watchdog_p95_ms is not None:
            evidence["watchdog_p95_ms"] = args.watchdog_p95_ms
        if args.status_p95_ms is not None:
            evidence["status_p95_ms"] = args.status_p95_ms
        if args.injection_fixtures_passed:
            evidence["injection_and_permission_revocation_fixtures_passed"] = True
        evidence["permission_recovery_evidence"] = bool(args.permission_recovery)
        evidence["rollback_evidence"] = bool(args.rollback_evidence)
        evidence["uninstall_evidence"] = bool(args.uninstall_evidence)
        evidence["signed_macos_package"] = bool(args.signed_macos_package)
        evidence["clean_linux_install"] = bool(args.clean_linux_install)
        result = run_offline(
            out_root=args.out,
            guard_suite_passed=bool(args.guard_suite_passed),
            release_evidence=evidence,
            platform_name=selected_platform,
        )
        print(json.dumps(result, sort_keys=True, indent=2))
        return 0
    result = run_live(
        platform_name=selected_platform,
        live=bool(args.live),
        spend_cap_usd=float(args.spend_cap_usd),
        out_root=args.out,
        evidence_path=args.evidence_json,
    )
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0 if result.get("ok") else 3


if __name__ == "__main__":
    raise SystemExit(main())
