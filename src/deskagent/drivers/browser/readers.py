"""Trusted registered readers and registry for browser outcome checks.

Readers perform independent authorized read-back outside the page DOM.  The
orders reader calls the loopback application's read-only selection endpoint
through the browser context's own cookie jar; it never trusts page text, a
toast message or planner claims.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ...contracts.errors import ContractError, ErrorCode
from ...contracts.ports import RegisteredSpec
from ...contracts.types import (
    Check,
    CheckOp,
    Scope,
    Task,
    Verdict,
    VerdictState,
    is_opaque_id,
)
from .session import BrowserSession, SiteProfile

if TYPE_CHECKING:
    pass

__all__ = [
    "BrowserReader",
    "BrowserRegistry",
    "OrdersReader",
    "ReadContext",
    "check_id_for",
]

_EVIDENCE_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


def check_id_for(check: Check) -> str:
    """Deterministic opaque check id derived from reader and field names."""
    candidate = f"{check.reader}.{check.field}"
    if is_opaque_id(candidate):
        return candidate
    return f"check.{abs(hash((check.reader, check.field))) % 10**12}"


@dataclass(frozen=True)
class ReadContext:
    scope: Scope
    task: Task | None
    origin: str
    session: BrowserSession
    expected_record_id: int | None
    expected_tenant: str | None
    clock_ns: Callable[[], int] = time.monotonic_ns


@runtime_checkable
class BrowserReader(Protocol):
    async def read(self, check: Check, context: ReadContext, deadline: int) -> Verdict:
        """Read one trusted outcome check independently before *deadline*."""
        ...


def _slot_text(task: Task | None, slot_name: str) -> str | None:
    if task is None:
        raise ContractError("expected_slot check requires an authorized task context")
    slot = task.slots.get(slot_name)
    if slot is None:
        raise ContractError("check expected_slot is not an authorized task slot")
    if slot.kind.value not in ("text", "int", "bool", "resource"):
        raise ContractError("check expected_slot must not be a secret reference")
    return str(slot.value)


class OrdersReader:
    """Independent read-back of persisted order selection through the fixture API."""

    async def read(self, check: Check, context: ReadContext, deadline: int) -> Verdict:
        now = int(context.clock_ns())
        check_id = check_id_for(check)
        remaining_ms = max(0, (deadline - now) // 1_000_000)
        if remaining_ms <= 0:
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=now,
            )
        if check.subject != "orders:selection":
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=int(context.clock_ns()),
            )
        if check.field not in {"selected", "record_id", "tenant", "confirmed"}:
            raise ContractError("check field is not supported by orders_reader")
        expected_slot_value: str | None = None
        if check.expected_slot is not None:
            expected_slot_value = _slot_text(context.task, check.expected_slot)
        try:
            status, payload = await context.session.trusted_get_json(
                "/api/selection", timeout_ms=min(remaining_ms, 5000)
            )
        except Exception:
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=int(context.clock_ns()),
            )
        if status != 200 or not isinstance(payload, dict):
            return Verdict(
                state=VerdictState.UNKNOWN,
                check_id=check_id,
                evidence_ref=None,
                observed_ns=int(context.clock_ns()),
            )
        raw_selection = payload.get("selection")
        selection: dict[str, Any] | None
        if isinstance(raw_selection, dict):
            selection = raw_selection
        elif raw_selection is None:
            selection = None
        else:
            selection = None
        account = context.scope.account
        base_ok = False
        order_id: int | None = None
        tenant_ok = False
        if selection is not None:
            raw_id = selection.get("order_id")
            raw_result = selection.get("result_id")
            raw_tenant = selection.get("tenant")
            raw_confirmed = selection.get("confirmed")
            if type(raw_id) is int and not isinstance(raw_id, bool):
                order_id = raw_id
            tenant_ok = isinstance(raw_tenant, str) and raw_tenant == account
            base_ok = (
                order_id is not None
                and isinstance(raw_result, str)
                and raw_result == str(order_id)
                and tenant_ok
                and raw_confirmed is True
            )
        expected_id = context.expected_record_id
        if expected_id is not None and order_id != expected_id:
            base_ok = False
        expected_tenant = context.expected_tenant
        if expected_tenant is not None and expected_tenant != account:
            base_ok = False
            tenant_ok = False
        field_value: str | bool | None
        if check.field == "selected":
            field_value = base_ok
        elif check.field == "confirmed":
            field_value = bool(
                selection is not None
                and selection.get("confirmed") is True
                and tenant_ok
                and (expected_id is None or order_id == expected_id)
            )
        elif check.field == "record_id":
            field_value = str(order_id) if base_ok and order_id is not None else None
        else:  # tenant
            raw_tenant = selection.get("tenant") if selection is not None else None
            field_value = raw_tenant if isinstance(raw_tenant, str) and base_ok else None

        op = check.op
        if op == CheckOp.EXISTS:
            passed = (
                field_value is True if isinstance(field_value, bool) else field_value is not None
            )
        elif op == CheckOp.ABSENT:
            passed = field_value is False if isinstance(field_value, bool) else field_value is None
        else:
            if field_value is None or expected_slot_value is None:
                passed = False
            elif op == CheckOp.EQ:
                passed = str(field_value) == expected_slot_value
            else:
                passed = expected_slot_value in str(field_value)
        evidence_ref: str | None = None
        if selection is not None and order_id is not None:
            candidate = f"orders:selection:{order_id}"
            if _EVIDENCE_SAFE_RE.fullmatch(candidate):
                evidence_ref = candidate
        return Verdict(
            state=VerdictState.PASS if passed else VerdictState.FAIL,
            check_id=check_id,
            evidence_ref=evidence_ref if passed else None,
            observed_ns=int(context.clock_ns()),
        )


class BrowserRegistry:
    """In-memory registry of site operations, readers and fields."""

    def __init__(self, profile: SiteProfile | None = None) -> None:
        self._operations: dict[str, RegisteredSpec] = {}
        self._skills: dict[str, RegisteredSpec] = {}
        self._readers: dict[str, RegisteredSpec] = {}
        self._fields: set[str] = set()
        if profile is not None:
            for op in profile.operations.values():
                self._operations[op.id] = RegisteredSpec(id=op.id, params=(), fields=())
            for reader in profile.readers.values():
                self._readers[reader.id] = RegisteredSpec(
                    id=reader.id,
                    params=tuple(reader.subjects),
                    fields=reader.fields,
                )
                self._fields.update(reader.fields)

    @property
    def operation_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._operations))

    @property
    def reader_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._readers))

    def register_operation(self, operation_id: str, params: Sequence[str] = ()) -> None:
        if not is_opaque_id(operation_id):
            raise ContractError("operation id must be an opaque identifier")
        clean = tuple(params)
        if any(not is_opaque_id(item) for item in clean):
            raise ContractError("operation parameters must be opaque identifiers")
        self._operations[operation_id] = RegisteredSpec(id=operation_id, params=clean)

    def register_skill(self, skill_id: str, params: Sequence[str] = ()) -> None:
        if not is_opaque_id(skill_id):
            raise ContractError("skill id must be an opaque identifier")
        clean = tuple(params)
        if any(not is_opaque_id(item) for item in clean):
            raise ContractError("skill parameters must be opaque identifiers")
        self._skills[skill_id] = RegisteredSpec(id=skill_id, params=clean)

    def register_reader(self, reader_id: str, fields: Sequence[str]) -> None:
        if not is_opaque_id(reader_id):
            raise ContractError("reader id must be an opaque identifier")
        clean = tuple(fields)
        if any(not is_opaque_id(item) for item in clean):
            raise ContractError("reader fields must be opaque identifiers")
        self._readers[reader_id] = RegisteredSpec(id=reader_id, fields=clean)
        self._fields.update(clean)

    def register_field(self, field_id: str) -> None:
        if not is_opaque_id(field_id):
            raise ContractError("field id must be an opaque identifier")
        self._fields.add(field_id)

    def get_operation(self, operation_id: str) -> RegisteredSpec | None:
        return self._operations.get(operation_id)

    def get_skill(self, skill_id: str) -> RegisteredSpec | None:
        return self._skills.get(skill_id)

    def get_reader(self, reader_id: str) -> RegisteredSpec | None:
        return self._readers.get(reader_id)

    def has_field(self, field_id: str) -> bool:
        return field_id in self._fields


def error_code_name(code: ErrorCode) -> str:
    """Stable diagnostic helper for tests and operator notes."""
    return str(code)
