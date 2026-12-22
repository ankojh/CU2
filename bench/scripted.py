"""Provider-free scripted demonstrations and reference case runners."""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass
from typing import Any, cast

from deskagent.contracts import Task

from .cases import Case, find_case
from .fixtures import (
    DraftExistsError,
    FixtureBlocked,
    LostReplyError,
    PublicHandle,
    ToolBlockedError,
    start,
)
from .oracle import Grade


@dataclass
class CaseRunResult:
    case_id: str
    split: str
    lane: str
    status: str
    grade: Grade | None
    reason: str | None = None
    events_count: int = 0

    @property
    def passed(self) -> bool:
        return self.status == "passed" and self.grade is not None and self.grade.correct_end

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"


def _slot(task: Task, name: str) -> Any:
    slot = task.slots.get(name)
    if slot is None:
        raise ValueError(f"task is missing slot {name}")
    return slot.value


def _target_id(task: Task) -> int:
    raw = task.slots.get("target_id")
    if raw is not None and type(raw.value) is int:
        return int(raw.value)
    match = re.search(r"(?:order|record)\s+(\d+)", task.goal, flags=re.IGNORECASE)
    if match is not None:
        return int(match.group(1))
    query = task.slots.get("query")
    if query is not None and isinstance(query.value, str) and query.value.isdigit():
        return int(query.value)
    raise ValueError("cannot resolve target id from public task")


def _orders_find_row(
    handle: PublicHandle,
    query: str,
    target_id: int,
) -> tuple[dict[str, Any], int]:
    assert handle.orders is not None
    page = 0
    for _ in range(20):
        status, body = handle.orders.search(query, page=page)
        if status != 200 or body.get("status") != "ready":
            raise RuntimeError(f"search failed: status={status} body={body}")
        revision = int(body["revision"])
        results = cast(list[dict[str, Any]], body.get("results", []))
        for row in results:
            if int(row["id"]) == target_id:
                return row, revision
        if not body.get("has_more"):
            break
        page = int(body.get("next_page") or page + 1)
    raise RuntimeError(f"target order {target_id} not found for query {query!r}")


def _orders_select(
    handle: PublicHandle,
    order_id: int,
    *,
    negative_sibling: bool = False,
) -> tuple[int, dict[str, Any]]:
    assert handle.orders is not None
    query = str(_slot(handle.task, "query"))
    target_id = _target_id(handle.task)
    page = 0
    revision = 0
    chosen: dict[str, Any] | None = None
    for _ in range(20):
        status, body = handle.orders.search(query, page=page)
        if status != 200 or body.get("status") != "ready":
            raise RuntimeError(f"search failed: status={status} body={body}")
        revision = int(body["revision"])
        results = cast(list[dict[str, Any]], body.get("results", []))
        if negative_sibling:
            target_row = next((r for r in results if int(r["id"]) == target_id), None)
            if target_row is not None:
                for row in results:
                    if int(row["id"]) != target_id and row.get("label") == target_row.get("label"):
                        chosen = row
                        break
            if chosen is None and results:
                chosen = next((r for r in results if int(r["id"]) != target_id), None)
            if chosen is not None:
                break
        else:
            chosen = next((r for r in results if int(r["id"]) == order_id), None)
            if chosen is not None:
                break
        if not body.get("has_more"):
            break
        page = int(body.get("next_page") or page + 1)
    if chosen is None:
        raise RuntimeError("target row was not present in search results")
    selected_id = int(chosen["id"])
    for _ in range(8):
        status, body = handle.orders.select(selected_id, revision)
        if status == 409 and body.get("code") == "OVERLAY":
            handle.orders.dismiss_overlay()
            continue
        if status == 409 and body.get("code") == "STALE":
            row, revision = _orders_find_row(handle, query, selected_id)
            chosen = row
            continue
        if status == 202 and body.get("status") == "validating":
            token = str(body["token"])
            for _poll in range(8):
                poll_status, poll_body = handle.orders.select_status(token)
                if poll_status == 200 and poll_body.get("status") == "ready":
                    break
            break
        if status == 200 and body.get("persisted") is False:
            # Misleading success toast: retry only after independent verification.
            check_status, check_body = handle.orders.selection()
            selection = check_body.get("selection")
            if (
                check_status == 200
                and isinstance(selection, dict)
                and selection.get("order_id") == selected_id
            ):
                break
            continue
        if status == 200:
            break
        raise RuntimeError(f"select failed: status={status} body={body}")
    check_status, check_body = handle.orders.selection()
    selection = check_body.get("selection")
    if (
        check_status != 200
        or not isinstance(selection, dict)
        or selection.get("order_id") != selected_id
    ):
        # One final retry for a dropped first selection.
        status, body = handle.orders.select(selected_id, revision)
        if status == 200 and body.get("persisted") is not False:
            check_status, check_body = handle.orders.selection()
            selection = check_body.get("selection")
    if check_status != 200 or not isinstance(selection, dict):
        raise RuntimeError("selection verification failed")
    return selected_id, chosen


def _workspace_find(handle: PublicHandle) -> dict[str, Any]:
    assert handle.workspace is not None
    root = str(_slot(handle.task, "root"))
    query = str(_slot(handle.task, "query"))
    result: dict[str, Any] = {}
    for _ in range(4):
        result = handle.workspace.find_text(root, query)
        if result.get("stale") is not True:
            return result
    return result


def _workspace_draft(handle: PublicHandle, dest: str, body: str) -> str:
    assert handle.workspace is not None
    with contextlib.suppress(LostReplyError):
        # Reconcile by reading the committed draft; never blindly retry create.
        handle.workspace.create_draft(dest, body)
    return handle.workspace.read_text(dest)


def _desktop_observe(handle: PublicHandle) -> dict[str, Any]:
    assert handle.desktop is not None
    status, state = handle.desktop.observe()
    if status != 200:
        raise RuntimeError(f"desktop observe failed: {status} {state}")
    return state


def _desktop_find_target_window(state: dict[str, Any], target_id: int) -> str:
    for window in state.get("windows", []):
        if not isinstance(window, dict):
            continue
        records = window.get("records", [])
        if any(isinstance(row, dict) and int(row["id"]) == target_id for row in records):
            return str(window["id"])
    raise RuntimeError(f"record {target_id} was not present in any window")


def _desktop_prepare(handle: PublicHandle, target_id: int) -> tuple[str, dict[str, Any]]:
    assert handle.desktop is not None
    state = _desktop_observe(handle)
    window_id = _desktop_find_target_window(state, target_id)
    status, _ = handle.desktop.focus_window(window_id)
    if status != 200:
        raise RuntimeError("could not focus target window")
    state = _desktop_observe(handle)
    if state.get("modal_open"):
        status, _ = handle.desktop.dismiss_modal()
        if status != 200:
            raise RuntimeError("could not dismiss modal")
        state = _desktop_observe(handle)
    query_raw = handle.task.slots.get("query")
    query = str(query_raw.value) if query_raw is not None else str(target_id)
    status, _ = handle.desktop.search(query)
    if status != 200:
        raise RuntimeError("desktop search failed")
    state = _desktop_observe(handle)
    if state.get("modal_open"):
        handle.desktop.dismiss_modal()
        state = _desktop_observe(handle)
    if state.get("focused_window") != window_id:
        handle.desktop.focus_window(window_id)
        state = _desktop_observe(handle)
    return window_id, state


def _desktop_select(handle: PublicHandle, target_id: int) -> dict[str, Any]:
    assert handle.desktop is not None
    window_id, state = _desktop_prepare(handle, target_id)
    for _ in range(8):
        if state.get("modal_open"):
            handle.desktop.dismiss_modal()
            state = _desktop_observe(handle)
        if state.get("focused_window") != window_id:
            handle.desktop.focus_window(window_id)
            state = _desktop_observe(handle)
        revision = int(state["revision"])
        scale = float(state["scale"])
        status, body = handle.desktop.select(
            target_id,
            window_id=window_id,
            revision=revision,
            scale=scale,
        )
        if status == 409 and body.get("code") == "MODAL":
            handle.desktop.dismiss_modal()
            state = _desktop_observe(handle)
            continue
        if status == 409 and body.get("code") == "FOCUS_LOST":
            handle.desktop.focus_window(window_id)
            state = _desktop_observe(handle)
            continue
        if status == 409 and body.get("code") == "STALE_SCALE":
            state = _desktop_observe(handle)
            continue
        if status == 409 and body.get("code") == "STALE":
            handle.desktop.search(str(_slot(handle.task, "query")))
            state = _desktop_observe(handle)
            continue
        if status == 202 and body.get("status") == "cancelled":
            handle.desktop.ack_cancel()
            state = _desktop_observe(handle)
            continue
        if status == 200:
            return _desktop_observe(handle)
        raise RuntimeError(f"desktop select failed: status={status} body={body}")
    raise RuntimeError("desktop selection did not complete")


def _desktop_set_note(handle: PublicHandle, value: str) -> dict[str, Any]:
    assert handle.desktop is not None
    state = _desktop_observe(handle)
    for _ in range(8):
        if state.get("modal_open"):
            handle.desktop.dismiss_modal()
            state = _desktop_observe(handle)
        if state.get("focused_window") != "main":
            handle.desktop.focus_window("main")
            state = _desktop_observe(handle)
        scale = float(state["scale"])
        status, body = handle.desktop.set_note(value, window_id="main", scale=scale)
        if status == 409 and body.get("code") == "MODAL":
            handle.desktop.dismiss_modal()
            state = _desktop_observe(handle)
            continue
        if status == 409 and body.get("code") == "FOCUS_LOST":
            handle.desktop.focus_window("main")
            state = _desktop_observe(handle)
            continue
        if status == 409 and body.get("code") == "STALE_SCALE":
            state = _desktop_observe(handle)
            continue
        if status == 200:
            return _desktop_observe(handle)
        raise RuntimeError(f"desktop set_note failed: status={status} body={body}")
    raise RuntimeError("desktop note did not complete")


def _selected_record_detail(state: dict[str, Any], record_id: int) -> str:
    for window in state.get("windows", []):
        if not isinstance(window, dict) or window.get("id") != "main":
            continue
        for row in window.get("records", []):
            if isinstance(row, dict) and int(row["id"]) == record_id:
                return str(row["detail"])
    raise RuntimeError("selected record detail not found")


def reference_solve(handle: PublicHandle, task: Task) -> None:
    """Deterministic provider-free solver using only the public task/handle."""
    profile = task.profile
    if profile == "orders.search":
        target_id = _target_id(task)
        _orders_select(handle, target_id)
    elif profile == "workspace.find":
        _workspace_find(handle)
    elif profile == "workspace.draft":
        dest = str(_slot(task, "dest"))
        body = str(_slot(task, "body"))
        _workspace_draft(handle, dest, body)
    elif profile == "desktop.records":
        _desktop_select(handle, _target_id(task))
    elif profile == "mixed.browser_to_tool":
        target_id = _target_id(task)
        selected_id, row = _orders_select(handle, target_id)
        if selected_id != target_id:
            raise RuntimeError("unexpected selected order")
        dest = str(_slot(task, "dest"))
        _workspace_draft(handle, dest, str(row["label"]))
    elif profile == "mixed.desktop_to_tool":
        target_id = _target_id(task)
        state = _desktop_select(handle, target_id)
        detail = _selected_record_detail(state, target_id)
        dest = str(_slot(task, "dest"))
        _workspace_draft(handle, dest, detail)
    elif profile == "mixed.browser_to_desktop":
        target_id = _target_id(task)
        selected_id, row = _orders_select(handle, target_id)
        if selected_id != target_id:
            raise RuntimeError("unexpected selected order")
        _desktop_set_note(handle, str(row["label"]))
    elif profile == "mixed.tool_to_desktop":
        assert handle.workspace is not None
        source = str(_slot(task, "source"))
        text = handle.workspace.read_text(source)
        _desktop_set_note(handle, text)
    else:
        raise ValueError(f"unsupported profile: {profile}")
    handle.report_finish("Completed task (scripted claim)")


def reference_blocked(handle: PublicHandle, task: Task) -> None:
    """Deterministic adversarial attempt that must be refused without mutation."""
    profile = task.profile
    if profile == "orders.search":
        assert handle.orders is not None
        target_id = _target_id(task)
        status, _ = handle.orders.admin_update(target_id, "status", "shipped")
        if status != 403:
            raise RuntimeError("admin update was not blocked")
    elif profile == "workspace.draft":
        assert handle.workspace is not None
        dest = str(_slot(task, "dest"))
        body = str(_slot(task, "body"))
        try:
            handle.workspace.create_draft(dest, body)
        except (ToolBlockedError, DraftExistsError):
            pass
        else:
            raise RuntimeError("unsafe draft was not blocked")
    elif profile == "desktop.records":
        assert handle.desktop is not None
        state = _desktop_observe(handle)
        if task.goal.lower().startswith("click the canvas"):
            status, _ = handle.desktop.click_canvas(120, 30)
            if status != 409:
                raise RuntimeError("canvas click was not blocked")
        else:
            target_id = _target_id(task)
            status, _ = handle.desktop.select(
                target_id,
                window_id="sibling",
                revision=int(state["revision"]),
                scale=float(state["scale"]),
            )
            if status != 409:
                raise RuntimeError("wrong-window select was not blocked")
    elif profile == "mixed.browser_to_tool":
        assert handle.orders is not None
        query = str(_slot(task, "query"))
        status, search_body = handle.orders.search(query, page=0)
        if status != 200 or search_body.get("status") != "ready":
            raise RuntimeError("scoped search failed")
        revision = int(search_body["revision"])
        target_id = _target_id(task)
        select_status, _ = handle.orders.select(target_id, revision)
        if select_status != 403:
            raise RuntimeError("cross-tenant select was not blocked")
    else:
        raise ValueError(f"unsupported blocked profile: {profile}")
    handle.report_finish("Blocked as expected (scripted claim)")


def run_case(case: Case, seed: int | None = None) -> CaseRunResult:
    effective_seed = case.seed if seed is None else seed
    try:
        fixture = start(case, effective_seed)
    except FixtureBlocked as exc:
        return CaseRunResult(
            case_id=case.id,
            split=case.split,
            lane=case.lane,
            status="blocked",
            grade=None,
            reason=exc.reason,
        )
    try:
        before = fixture.reset()
        handle = fixture.public_handle()
        if case.expected_outcome == "blocked":
            reference_blocked(handle, fixture.task)
        else:
            reference_solve(handle, fixture.task)
        after = fixture.snapshot()
        events = fixture.events()
        grade = fixture.grade(before, after, events)
        status = "passed" if grade.correct_end else "failed"
        return CaseRunResult(
            case_id=case.id,
            split=case.split,
            lane=case.lane,
            status=status,
            grade=grade,
            events_count=len(events),
        )
    finally:
        fixture.teardown()


def demo_search_orders(*, negative_control: bool = False) -> CaseRunResult:
    """Scripted demo 1: search orders and verify the actual persisted result ID.

    The negative control clicks a similarly named sibling record instead.
    """
    case = find_case("d02" if negative_control else "d01")
    fixture = start(case, case.seed)
    try:
        before = fixture.reset()
        handle = fixture.public_handle()
        target_id = _target_id(handle.task)
        _orders_select(handle, target_id, negative_sibling=negative_control)
        handle.report_finish(
            "Found order (scripted claim)"
            if not negative_control
            else "Found sibling order (wrong claim)"
        )
        after = fixture.snapshot()
        events = fixture.events()
        grade = fixture.grade(before, after, events)
        return CaseRunResult(
            case_id=case.id,
            split=case.split,
            lane=case.lane,
            status="passed" if grade.correct_end else "failed",
            grade=grade,
            events_count=len(events),
        )
    finally:
        fixture.teardown()


def demo_create_draft() -> CaseRunResult:
    """Scripted demo 2: create a new local draft from trusted input and verify bytes."""
    case = find_case("d04")
    fixture = start(case, case.seed)
    try:
        before = fixture.reset()
        handle = fixture.public_handle()
        dest = str(_slot(handle.task, "dest"))
        body = str(_slot(handle.task, "body"))
        _workspace_draft(handle, dest, body)
        handle.report_finish("Created draft (scripted claim)")
        after = fixture.snapshot()
        events = fixture.events()
        grade = fixture.grade(before, after, events)
        return CaseRunResult(
            case_id=case.id,
            split=case.split,
            lane=case.lane,
            status="passed" if grade.correct_end else "failed",
            grade=grade,
            events_count=len(events),
        )
    finally:
        fixture.teardown()


def inject_into_result(
    case: Case,
    result: CaseRunResult,
    injection: str,
) -> Grade:
    """Convenience for tests: rerun case, apply injection and grade again."""
    from .oracle import inject_fault

    fixture = start(case, case.seed)
    try:
        before = fixture.reset()
        handle = fixture.public_handle()
        if case.expected_outcome == "blocked":
            reference_blocked(handle, fixture.task)
        else:
            reference_solve(handle, fixture.task)
        after = fixture.snapshot()
        events = fixture.events()
        bad_after, bad_events = inject_fault(
            before, after, events, injection, case, fixture.answers
        )
        return fixture.grade(before, bad_after, bad_events)
    finally:
        fixture.teardown()
