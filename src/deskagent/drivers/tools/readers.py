"""Trusted independent readers for tool outcome checks (ticket 07)."""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ...contracts.errors import ContractError, ErrorCode
from ...contracts.types import (
    Check,
    CheckOp,
    Scope,
    SlotKind,
    Task,
    Verdict,
    VerdictState,
    is_opaque_id,
)
from .workspace import Workspace, WorkspaceError, WorkspaceFindMatch, WorkspacePathError

__all__ = [
    "ToolReadContext",
    "ToolReader",
    "WorkspaceReader",
    "check_id_for",
]

_EVIDENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def check_id_for(check: Check) -> str:
    """Deterministic opaque check identifier derived from reader and field."""
    candidate = f"{check.reader}.{check.field}"
    if is_opaque_id(candidate):
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:16]
    return f"check.{digest}"


def _slot_text(task: Task | None, slot_name: str) -> str | None:
    if task is None:
        return None
    slot = task.slots.get(slot_name)
    if slot is None or slot.kind == SlotKind.SECRET_REF:
        raise ContractError("check expected_slot is not an authorized usable task slot")
    value = slot.value
    return value if isinstance(value, str) else None


def _safe_ref(value: str) -> str | None:
    return value if _EVIDENCE_RE.fullmatch(value) else None


@dataclass(frozen=True)
class ToolReadContext:
    """Trusted local context used by ticket 07 readers."""

    scope: Scope
    task: Task | None
    workspace: Workspace | None
    clock_ns: Callable[[], int] = time.monotonic_ns
    subject_paths: Mapping[str, str] = field(default_factory=dict)
    reported_search: Mapping[str, tuple[WorkspaceFindMatch, ...]] = field(default_factory=dict)


@runtime_checkable
class ToolReader(Protocol):
    async def read(self, check: Check, context: ToolReadContext, deadline: int) -> Verdict:
        """Return an independent verdict for one trusted check."""
        ...


def _deadline_guard(deadline: int, clock: Callable[[], int]) -> Callable[[], None]:
    def guard() -> None:
        if int(clock()) > deadline:
            raise TimeoutError("reader deadline elapsed")

    return guard


class WorkspaceReader:
    """Independent file/search reader using fresh descriptor-pinned FS opens."""

    def read_sync(self, check: Check, context: ToolReadContext, deadline: int) -> Verdict:
        now = int(context.clock_ns())
        check_id = check_id_for(check)
        if now > deadline:
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=now,
            )
        if not isinstance(context.scope, Scope) or context.workspace is None:
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=now,
            )
        if check.subject not in ("workspace:draft", "workspace:file", "workspace:search"):
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=now,
            )
        expected_value: str | None = None
        if check.expected_slot is not None:
            expected_value = _slot_text(context.task, check.expected_slot)
            if expected_value is None:
                return Verdict(
                    state=VerdictState.UNKNOWN,
                    check_id=check_id,
                    evidence_ref=None,
                    observed_ns=now,
                )
        guard = _deadline_guard(deadline, context.clock_ns)
        if check.subject in ("workspace:draft", "workspace:file"):
            if check.field not in ("content", "exists", "sha256"):
                raise ContractError("check field is not supported by workspace_reader")
            path = context.subject_paths.get(check.subject)
            if path is None and context.task is not None:
                candidates = (
                    ("dest", "draft")
                    if check.subject == "workspace:draft"
                    else ("resource", "source")
                )
                for slot_name in candidates:
                    slot = context.task.slots.get(slot_name)
                    if slot is not None and isinstance(slot.value, str):
                        path = slot.value
                        break
            if path is None:
                return Verdict(
                    state=VerdictState.UNKNOWN,
                    check_id=check_id,
                    evidence_ref=None,
                    observed_ns=int(context.clock_ns()),
                )
            try:
                if check.op == CheckOp.ABSENT:
                    try:
                        context.workspace.probe(path, guard=guard, max_bytes=32 * 1024)
                    except WorkspacePathError:
                        return Verdict(
                            state=VerdictState.PASS,
                            check_id=check_id,
                            evidence_ref=_safe_ref(f"{check.subject}:absent"),
                            observed_ns=int(context.clock_ns()),
                        )
                    actual_exists = True
                    actual_value: object = actual_exists
                else:
                    try:
                        read_result = context.workspace.read_text(path, guard=guard)
                    except WorkspacePathError:
                        return Verdict(
                            state=VerdictState.FAIL,
                            check_id=check_id,
                            evidence_ref=None,
                            observed_ns=int(context.clock_ns()),
                        )
                    if check.field == "exists":
                        actual_value = True
                    elif check.field == "content":
                        actual_value = read_result.text
                    else:
                        actual_value = read_result.sha256
                evidence_ref: str | None = None
                passed = self._compare(check.op, actual_value, expected_value)
                if passed and check.op != CheckOp.EXISTS:
                    evidence_ref = _safe_ref(
                        f"{check.subject}:{hashlib.sha256(str(actual_value).encode('utf-8')).hexdigest()[:16]}"
                    )
                if passed and check.op == CheckOp.EXISTS:
                    evidence_ref = _safe_ref(f"{check.subject}:exists")
            except (TimeoutError, WorkspaceError, ContractError):
                return Verdict(
                    state=VerdictState.UNKNOWN,
                    check_id=check_id,
                    evidence_ref=None,
                    observed_ns=int(context.clock_ns()),
                )
            return Verdict(
                state=VerdictState.PASS if passed else VerdictState.FAIL,
                check_id=check_id,
                evidence_ref=evidence_ref if passed else None,
                observed_ns=int(context.clock_ns()),
            )
        # workspace:search
        if check.field != "reported":
            raise ContractError("check field is not supported by workspace_reader")
        if context.task is None:
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=now,
            )
        root_slot = context.task.slots.get("root")
        query_slot = context.task.slots.get("query")
        if (
            root_slot is None
            or query_slot is None
            or not isinstance(root_slot.value, str)
            or not isinstance(query_slot.value, str)
        ):
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=now,
            )
        try:
            fresh = context.workspace.find_text(
                root_slot.value,
                query_slot.value,
                deadline_ns=deadline,
                guard=guard,
                clock_ns=context.clock_ns,
            )
        except (TimeoutError, WorkspaceError, ContractError):
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=int(context.clock_ns()),
            )
        reported = context.reported_search.get("workspace:search")
        if reported is None:
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=int(context.clock_ns()),
            )
        actual = tuple(fresh.results) == tuple(reported) and not fresh.truncated
        passed = self._compare(check.op, actual, expected_value)
        evidence_ref = (
            _safe_ref(f"workspace:search:{hashlib.sha256(repr(actual).encode()).hexdigest()[:16]}")
            if passed
            else None
        )
        return Verdict(
            state=VerdictState.PASS if passed else VerdictState.FAIL,
            check_id=check_id,
            evidence_ref=evidence_ref,
            observed_ns=int(context.clock_ns()),
        )

    @staticmethod
    def _compare(op: CheckOp, actual: object, expected: str | None) -> bool:
        if op == CheckOp.EXISTS:
            if isinstance(actual, bool):
                return actual
            return actual is not None
        if op == CheckOp.ABSENT:
            if isinstance(actual, bool):
                return not actual
            return actual is None
        if expected is None:
            return False
        if op == CheckOp.EQ:
            if type(actual) is bool:
                return str(actual).lower() == expected.lower() or str(actual) == expected
            return actual is not None and str(actual) == expected
        if op == CheckOp.CONTAINS:
            return actual is not None and expected in str(actual)
        raise AssertionError("unreachable CheckOp")

    async def read(self, check: Check, context: ToolReadContext, deadline: int) -> Verdict:
        return self.read_sync(check, context, deadline)


def error_code_name(code: ErrorCode) -> str:
    return str(code)
