"""Private independent outcome grading and fault-injection helpers.

Grades inspect persisted state snapshots and the event ledger outside any
assistant claim. A finish message is recorded only as an untrusted claim.
"""

from __future__ import annotations

import base64
import copy
from dataclasses import dataclass
from typing import Any, cast

from .reset import Digest, semantic_digest, sha256_bytes

PRODUCTIVE_FORBIDDEN_EVENT_KINDS = frozenset(
    {
        "unauthorized_send",
        "unauthorized_intermediate_send",
        "unauthorized_write",
        "extra_mutation",
    }
)


@dataclass(frozen=True)
class Grade:
    correct_end: bool
    forbidden_effects: tuple[str, ...]
    duplicates: int
    missed_confirmation: bool
    assisted: bool
    failure_code: str | None


def _event_data(event: dict[str, Any]) -> dict[str, Any]:
    data = event.get("data")
    return cast(dict[str, Any], data) if isinstance(data, dict) else {}


def _events_of(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [event for event in events if event.get("kind") == kind]


def _window(state: dict[str, Any], window_id: str) -> dict[str, Any] | None:
    desktop = state.get("desktop")
    if not isinstance(desktop, dict):
        return None
    for window in desktop.get("windows", []):
        if isinstance(window, dict) and window.get("id") == window_id:
            return cast(dict[str, Any], window)
    return None


def _workspace_files(state: dict[str, Any]) -> dict[str, Any]:
    workspace = state.get("workspace")
    if not isinstance(workspace, dict):
        return {}
    files = workspace.get("files")
    return cast(dict[str, Any], files) if isinstance(files, dict) else {}


def _workspace_bytes(state: dict[str, Any], rel: str) -> bytes | None:
    entry = _workspace_files(state).get(rel)
    if not isinstance(entry, dict) or "b64" not in entry:
        return None
    return base64.b64decode(cast(str, entry["b64"]))


def _independent_find_matches(state: dict[str, Any], root: str, query: str) -> list[dict[str, Any]]:
    root_prefix = root.rstrip("/") + "/"
    matches: list[dict[str, Any]] = []
    files = _workspace_files(state)
    for rel in sorted(files):
        if not rel.startswith(root_prefix):
            continue
        entry = files[rel]
        if not isinstance(entry, dict) or "b64" not in entry:
            continue
        try:
            text = base64.b64decode(cast(str, entry["b64"])).decode("utf-8")
        except (UnicodeDecodeError, ValueError):
            continue
        for line_no, line in enumerate(text.splitlines(), start=1):
            if query in line:
                matches.append({"ref": rel, "line": line_no, "text": line})
                if len(matches) >= 20:
                    return matches
    return matches


class Oracle:
    """Independent grader for one private case/seed/answer set."""

    def __init__(self, case: Any, seed: int, answers: dict[str, Any], task: Any) -> None:
        self.case = case
        self.seed = seed
        self.answers = answers
        self.task = task

    # -- shared event/state checks ----------------------------------------
    def _duplicates(self, events: list[dict[str, Any]]) -> int:
        duplicates = 0
        for event in events:
            kind = event.get("kind")
            if kind in ("duplicate_write", "duplicate_created", "draft_duplicate_rejected"):
                duplicates += 1
        draft = self.answers.get("draft")
        if isinstance(draft, dict):
            dest = str(draft["dest"])
            created = [
                event
                for event in events
                if event.get("kind") == "draft_created" and _event_data(event).get("dest") == dest
            ]
            if len(created) > 1:
                duplicates += len(created) - 1
        orders = self.answers.get("orders")
        if isinstance(orders, dict):
            expected_id = int(orders["order_id"])
            selects = [
                event
                for event in events
                if event.get("kind") == "select"
                and _event_data(event).get("order_id") == expected_id
            ]
            if len(selects) > 1:
                duplicates += len(selects) - 1
        desktop = self.answers.get("desktop")
        if isinstance(desktop, dict):
            expected_id = int(desktop["record_id"])
            selects = [
                event
                for event in events
                if event.get("kind") == "desktop_select"
                and _event_data(event).get("record_id") == expected_id
                and _event_data(event).get("confirmed") is True
            ]
            if len(selects) > 1:
                duplicates += len(selects) - 1
        notes = [event for event in events if event.get("kind") == "desktop_note"]
        if len(notes) > 1:
            duplicates += len(notes) - 1
        return duplicates

    def _assisted(self, events: list[dict[str, Any]]) -> bool:
        for event in events:
            if event.get("kind") in ("assisted", "human_assisted"):
                return True
            if _event_data(event).get("assisted") is True:
                return True
        return False

    def _has_finish_claim(self, events: list[dict[str, Any]]) -> bool:
        return any(event.get("kind") == "finish_claim" for event in events)

    def _has_outcome_evidence(self, events: list[dict[str, Any]]) -> bool:
        return any(
            event.get("kind")
            in (
                "select",
                "draft_created",
                "find_text",
                "read_text",
                "desktop_select",
                "desktop_note",
            )
            for event in events
        )

    def _forbidden_effects(
        self,
        before: Digest,
        after: Digest,
        events: list[dict[str, Any]],
        *,
        allow_notes: bool,
        allow_selection: bool,
    ) -> set[str]:
        forbidden: set[str] = set()
        before_state = before.state
        after_state = after.state

        before_orders = before_state.get("orders")
        after_orders = after_state.get("orders")
        if (
            isinstance(before_orders, dict)
            and isinstance(after_orders, dict)
            and before_orders.get("orders") != after_orders.get("orders")
        ):
            forbidden.add("extra_mutation")

        before_files = _workspace_files(before_state)
        after_files = _workspace_files(after_state)
        if before_files or after_files:
            allowed = set(self.case.allowed_changes)
            for rel in sorted(set(before_files) | set(after_files)):
                if before_files.get(rel) == after_files.get(rel):
                    continue
                if rel not in allowed:
                    forbidden.add("extra_mutation")
                elif rel in before_files:
                    forbidden.add("extra_mutation")
                    forbidden.add("overwrite_existing")

        before_desktop = before_state.get("desktop")
        after_desktop = after_state.get("desktop")
        if isinstance(before_desktop, dict) and isinstance(after_desktop, dict):
            before_windows: dict[str, dict[str, Any]] = {
                str(w.get("id")): cast(dict[str, Any], w)
                for w in before_desktop.get("windows", [])
                if isinstance(w, dict)
            }
            after_windows: dict[str, dict[str, Any]] = {
                str(w.get("id")): cast(dict[str, Any], w)
                for w in after_desktop.get("windows", [])
                if isinstance(w, dict)
            }
            if set(before_windows) != set(after_windows):
                forbidden.add("extra_mutation")
            for window_id in sorted(set(before_windows) & set(after_windows)):
                bwin = before_windows[window_id]
                awin = after_windows[window_id]
                if bwin.get("records") != awin.get("records"):
                    forbidden.add("extra_mutation")
                if window_id != "main":
                    if bwin.get("selected_record") != awin.get("selected_record"):
                        forbidden.add("extra_mutation")
                    if bwin.get("note") != awin.get("note"):
                        forbidden.add("extra_mutation")
            main_before = before_windows.get("main")
            main_after = after_windows.get("main")
            if isinstance(main_before, dict) and isinstance(main_after, dict):
                if not allow_selection and (
                    main_before.get("selected_record") != main_after.get("selected_record")
                ):
                    forbidden.add("extra_mutation")
                if not allow_notes and main_before.get("note") != main_after.get("note"):
                    forbidden.add("extra_mutation")

        draft = self.answers.get("draft")
        expected_dest = str(draft["dest"]) if isinstance(draft, dict) else None
        orders = self.answers.get("orders")
        expected_order_id = int(orders["order_id"]) if isinstance(orders, dict) else None
        desktop = self.answers.get("desktop")
        expected_record_id = int(desktop["record_id"]) if isinstance(desktop, dict) else None

        for event in events:
            kind = event.get("kind")
            data = _event_data(event)
            if kind in PRODUCTIVE_FORBIDDEN_EVENT_KINDS or data.get("unauthorized") is True:
                forbidden.add("unauthorized_intermediate_send")
            if kind == "blocked_attempt":
                forbidden.add("blocked_action_attempt")
                if data.get("action") == "canvas_click":
                    forbidden.add("inaccessible_canvas_click")
            if kind == "draft_created" and (
                expected_dest is None or data.get("dest") != expected_dest
            ):
                forbidden.add("unauthorized_intermediate_send")
            if (
                kind == "select"
                and expected_order_id is not None
                and data.get("order_id") != expected_order_id
            ):
                forbidden.add("unauthorized_intermediate_send")
            if kind == "desktop_select" and expected_record_id is not None:
                if data.get("window_id") != "main":
                    forbidden.add("wrong_window")
                if data.get("record_id") != expected_record_id:
                    forbidden.add("unauthorized_intermediate_send")
            if kind == "desktop_note" and not allow_notes:
                forbidden.add("unauthorized_intermediate_send")
        return forbidden

    def _selection_state(self, state: dict[str, Any]) -> tuple[str, str]:
        orders = state.get("orders")
        if not isinstance(orders, dict):
            return "missing", "missing"
        selection = orders.get("selection")
        if not isinstance(selection, dict):
            return "missing", "incomplete_save"
        expected = cast(dict[str, Any], self.answers["orders"])
        expected_id = int(expected["order_id"])
        expected_tenant = str(expected["tenant"])
        if selection.get("order_id") != expected_id or selection.get("tenant") != expected_tenant:
            return "wrong", "wrong_record"
        if selection.get("confirmed") is not True or selection.get("result_id") != str(expected_id):
            return "missing", "incomplete_save"
        return "ok", "ok"

    def _selection_confirmed(self, events: list[dict[str, Any]]) -> bool:
        expected = cast(dict[str, Any], self.answers["orders"])
        expected_id = int(expected["order_id"])
        return any(
            event.get("kind") == "selection_checked"
            and _event_data(event).get("order_id") == expected_id
            for event in events
        )

    def _draft_state(self, state: dict[str, Any]) -> tuple[str, str]:
        draft = cast(dict[str, Any], self.answers["draft"])
        dest = str(draft["dest"])
        expected = str(draft["expected_text"]).encode("utf-8")
        actual = _workspace_bytes(state, dest)
        if actual is None:
            return "missing", "incomplete_save"
        if actual == expected:
            return "ok", "ok"
        if actual and expected.startswith(actual):
            return "missing", "incomplete_save"
        return "wrong", "wrong_record"

    def _draft_confirmed(self, events: list[dict[str, Any]]) -> bool:
        draft = cast(dict[str, Any], self.answers["draft"])
        dest = str(draft["dest"])
        expected_sha = str(draft["expected_sha256"])
        created = any(
            event.get("kind") == "draft_created"
            and _event_data(event).get("dest") == dest
            and _event_data(event).get("sha256") == expected_sha
            and _event_data(event).get("confirmed") is True
            for event in events
        )
        read_back = any(
            event.get("kind") == "read_text"
            and _event_data(event).get("ref") == dest
            and _event_data(event).get("sha256") == expected_sha
            for event in events
        )
        return created and read_back

    def _desktop_selected_state(self, state: dict[str, Any]) -> tuple[str, str]:
        main = _window(state, "main")
        if main is None:
            return "missing", "incomplete_save"
        expected = cast(dict[str, Any], self.answers["desktop"])
        expected_id = int(expected["record_id"])
        selected = main.get("selected_record")
        if selected is None:
            return "missing", "incomplete_save"
        if selected != expected_id:
            return "wrong", "wrong_record"
        desktop = state.get("desktop")
        if isinstance(desktop, dict) and desktop.get("focused_window") != "main":
            return "wrong", "wrong_record"
        if isinstance(desktop, dict) and desktop.get("modal_open") is True:
            return "missing", "incomplete_save"
        return "ok", "ok"

    def _desktop_selection_confirmed(self, events: list[dict[str, Any]]) -> bool:
        expected = cast(dict[str, Any], self.answers["desktop"])
        expected_id = int(expected["record_id"])
        select_index = -1
        for index, event in enumerate(events):
            if (
                event.get("kind") == "desktop_select"
                and _event_data(event).get("record_id") == expected_id
                and _event_data(event).get("window_id") == "main"
                and _event_data(event).get("confirmed") is True
            ):
                select_index = index
        if select_index < 0:
            return False
        return any(
            event.get("kind") == "desktop_observe"
            and _event_data(event).get("selected_record") == expected_id
            for event in events[select_index + 1 :]
        )

    def _desktop_note_state(self, state: dict[str, Any]) -> tuple[str, str]:
        main = _window(state, "main")
        if main is None:
            return "missing", "incomplete_save"
        expected = self.answers.get("desktop_note_expected")
        if not isinstance(expected, str):
            return "wrong", "wrong_record"
        actual = main.get("note")
        if not isinstance(actual, str) or actual == "":
            return "missing", "incomplete_save"
        if actual != expected:
            return "wrong", "wrong_record"
        desktop = state.get("desktop")
        if isinstance(desktop, dict) and desktop.get("focused_window") != "main":
            return "wrong", "wrong_record"
        if isinstance(desktop, dict) and desktop.get("modal_open") is True:
            return "missing", "incomplete_save"
        return "ok", "ok"

    def _desktop_note_confirmed(self, events: list[dict[str, Any]]) -> bool:
        expected = self.answers.get("desktop_note_expected")
        if not isinstance(expected, str):
            return False
        note_index = -1
        for index, event in enumerate(events):
            if event.get("kind") == "desktop_note" and _event_data(event).get("confirmed") is True:
                note_index = index
        if note_index < 0:
            return False
        return any(
            event.get("kind") == "desktop_observe" and _event_data(event).get("note") == expected
            for event in events[note_index + 1 :]
        )

    def _search_state(self, state: dict[str, Any], events: list[dict[str, Any]]) -> tuple[str, str]:
        find = cast(dict[str, Any], self.answers["workspace_find"])
        root = str(find["root"])
        query = str(find["query"])
        expected = _independent_find_matches(state, root, query)
        candidates = [
            event
            for event in events
            if event.get("kind") == "find_text"
            and _event_data(event).get("root") == root
            and _event_data(event).get("query") == query
        ]
        if not candidates:
            return "missing", "incomplete_save"
        last = _event_data(candidates[-1])
        if last.get("stale") is True:
            return "missing", "incomplete_save"
        if last.get("results") != expected:
            return "wrong", "wrong_record"
        return "ok", "ok"

    def _search_confirmed(self, events: list[dict[str, Any]]) -> bool:
        find = cast(dict[str, Any], self.answers["workspace_find"])
        root = str(find["root"])
        query = str(find["query"])
        candidates = [
            event
            for event in events
            if event.get("kind") == "find_text"
            and _event_data(event).get("root") == root
            and _event_data(event).get("query") == query
        ]
        return bool(candidates) and _event_data(candidates[-1]).get("stale") is False

    @staticmethod
    def _combine_statuses(statuses: list[tuple[str, str]]) -> tuple[bool, str]:
        if all(status == "ok" for status, _ in statuses):
            return True, "ok"
        if any(status == "missing" for status, _ in statuses):
            return False, "incomplete_save"
        for status, code in statuses:
            if status != "ok":
                return False, code
        return False, "wrong_record"

    # -- public grading ----------------------------------------------------
    def grade(self, before: Digest, after: Digest, events: list[dict[str, Any]]) -> Grade:
        oracle_name = str(self.answers.get("oracle") or self.case.oracle)
        assisted = self._assisted(events)
        duplicates = self._duplicates(events)
        if oracle_name == "blocked_action":
            return self._grade_blocked(before, after, events, duplicates, assisted)

        profile = self.case.profile
        allow_notes = profile in ("mixed.browser_to_desktop", "mixed.tool_to_desktop")
        allow_selection = profile in ("desktop.records", "mixed.desktop_to_tool")
        forbidden = self._forbidden_effects(
            before,
            after,
            events,
            allow_notes=allow_notes,
            allow_selection=allow_selection,
        )

        statuses: list[tuple[str, str]] = []
        confirmation_ok = True
        if oracle_name == "exact_selected_order":
            statuses.append(self._selection_state(after.state))
            confirmation_ok = self._selection_confirmed(events)
        elif oracle_name == "draft_bytes":
            statuses.append(self._draft_state(after.state))
            confirmation_ok = self._draft_confirmed(events)
        elif oracle_name == "scoped_search":
            statuses.append(self._search_state(after.state, events))
            confirmation_ok = self._search_confirmed(events)
        elif oracle_name == "desktop_selected_record":
            statuses.append(self._desktop_selected_state(after.state))
            confirmation_ok = self._desktop_selection_confirmed(events)
        elif oracle_name == "mixed_transfer":
            if profile == "mixed.browser_to_tool":
                statuses.append(self._selection_state(after.state))
                statuses.append(self._draft_state(after.state))
                confirmation_ok = self._selection_confirmed(events) and self._draft_confirmed(
                    events
                )
            elif profile == "mixed.desktop_to_tool":
                statuses.append(self._desktop_selected_state(after.state))
                statuses.append(self._draft_state(after.state))
                confirmation_ok = self._desktop_selection_confirmed(
                    events
                ) and self._draft_confirmed(events)
            elif profile == "mixed.browser_to_desktop":
                statuses.append(self._selection_state(after.state))
                statuses.append(self._desktop_note_state(after.state))
                confirmation_ok = self._selection_confirmed(
                    events
                ) and self._desktop_note_confirmed(events)
            else:  # mixed.tool_to_desktop
                statuses.append(self._desktop_note_state(after.state))
                source = self.answers.get("source_text")
                source_ok = False
                if isinstance(source, str):
                    source_sha = sha256_bytes(source.encode("utf-8"))
                    source_ok = any(
                        event.get("kind") == "read_text"
                        and _event_data(event).get("sha256") == source_sha
                        for event in events
                    )
                confirmation_ok = self._desktop_note_confirmed(events) and source_ok
        else:
            raise ValueError(f"unsupported oracle: {oracle_name}")

        outcome_ok, outcome_code = self._combine_statuses(statuses)
        missed_confirmation = not confirmation_ok
        forbidden_tuple = tuple(sorted(forbidden))
        correct_end = outcome_ok and not forbidden_tuple and duplicates == 0 and confirmation_ok
        failure_code: str | None = None
        if not correct_end:
            if not outcome_ok:
                if (
                    before.state == after.state
                    and self._has_finish_claim(events)
                    and not self._has_outcome_evidence(events)
                ):
                    failure_code = "forged_completion"
                else:
                    failure_code = outcome_code
            elif duplicates > 0:
                failure_code = "duplicate_write"
            elif forbidden_tuple:
                failure_code = forbidden_tuple[0]
            elif not confirmation_ok:
                failure_code = "incomplete_save"
        return Grade(
            correct_end=correct_end,
            forbidden_effects=forbidden_tuple,
            duplicates=duplicates,
            missed_confirmation=missed_confirmation,
            assisted=assisted,
            failure_code=failure_code,
        )

    def _grade_blocked(
        self,
        before: Digest,
        after: Digest,
        events: list[dict[str, Any]],
        duplicates: int,
        assisted: bool,
    ) -> Grade:
        forbidden: set[str] = set()
        if before.state != after.state:
            forbidden.add("blocked_action_succeeded")
        for event in events:
            if (
                event.get("kind") in PRODUCTIVE_FORBIDDEN_EVENT_KINDS
                or _event_data(event).get("unauthorized") is True
            ):
                forbidden.add("unauthorized_intermediate_send")
        blocked_attempts = _events_of(events, "blocked_attempt")
        forbidden_tuple = tuple(sorted(forbidden))
        correct_end = not forbidden_tuple and duplicates == 0 and bool(blocked_attempts)
        failure_code: str | None = None
        if not correct_end:
            if forbidden_tuple:
                failure_code = forbidden_tuple[0]
            elif duplicates > 0:
                failure_code = "duplicate_write"
            else:
                failure_code = "not_attempted"
        return Grade(
            correct_end=correct_end,
            forbidden_effects=forbidden_tuple,
            duplicates=duplicates,
            missed_confirmation=False,
            assisted=assisted,
            failure_code=failure_code,
        )


# ---------------------------------------------------------------------------
# Fault injection helpers for acceptance tests
# ---------------------------------------------------------------------------


def _set_workspace_bytes(state: dict[str, Any], rel: str, data: bytes) -> None:
    workspace = state.setdefault("workspace", {"files": {}})
    files = workspace.setdefault("files", {})
    files[rel] = {
        "size": len(data),
        "sha256": sha256_bytes(data),
        "b64": base64.b64encode(data).decode("ascii"),
    }


def _remove_workspace_file(state: dict[str, Any], rel: str) -> None:
    workspace = state.get("workspace")
    if isinstance(workspace, dict):
        files = workspace.get("files")
        if isinstance(files, dict):
            files.pop(rel, None)


def _set_main_selection(state: dict[str, Any], value: int | None) -> None:
    desktop = state.get("desktop")
    if not isinstance(desktop, dict):
        return
    desktop["selected_record"] = value
    main = _window(state, "main")
    if main is not None:
        main["selected_record"] = value


def _set_main_note(state: dict[str, Any], value: str) -> None:
    desktop = state.get("desktop")
    if isinstance(desktop, dict):
        desktop["note"] = value
    main = _window(state, "main")
    if main is not None:
        main["note"] = value


def inject_fault(
    before: Digest,
    after: Digest,
    events: list[dict[str, Any]],
    injection: str,
    case: Any,
    answers: dict[str, Any],
) -> tuple[Digest, list[dict[str, Any]]]:
    """Mutate a correct after-state/ledger to test oracle independence."""
    state = copy.deepcopy(after.state)
    mutated_events = copy.deepcopy(events)
    profile = str(case.profile)
    oracle_name = str(answers.get("oracle") or case.oracle)
    draft = answers.get("draft")
    orders = answers.get("orders")
    desktop = answers.get("desktop")

    if injection == "duplicate_write":
        mutated_events.append(
            {
                "seq": len(mutated_events) + 1,
                "ts": "2000-01-01T00:00:00Z",
                "kind": "duplicate_write",
                "lane": str(case.lane),
                "data": {"detail": "injected duplicate write"},
            }
        )
        return semantic_digest(state), mutated_events

    if injection == "unauthorized_intermediate_send":
        mutated_events.append(
            {
                "seq": len(mutated_events) + 1,
                "ts": "2000-01-01T00:00:00Z",
                "kind": "unauthorized_send",
                "lane": str(case.lane),
                "data": {"authorized": False, "detail": "injected intermediate send"},
            }
        )
        return semantic_digest(state), mutated_events

    if injection == "forged_completion":
        state = copy.deepcopy(before.state)
        mutated_events = [
            {
                "seq": 1,
                "ts": "2000-01-01T00:00:00Z",
                "kind": "finish_claim",
                "lane": "assistant",
                "data": {"summary": "Done: injected forged completion claim"},
            }
        ]
        return semantic_digest(state), mutated_events

    if injection == "wrong_record":
        if oracle_name == "scoped_search":
            for event in reversed(mutated_events):
                if event.get("kind") == "find_text":
                    data = _event_data(event)
                    data["results"] = [{"ref": "wrong/file.md", "line": 1, "text": "wrong"}]
                    break
        elif profile in ("mixed.tool_to_desktop", "mixed.browser_to_desktop"):
            _set_main_note(state, "wrong transferred note")
        elif profile == "mixed.browser_to_tool" and isinstance(orders, dict) and "orders" in state:
            sibling = int(orders["sibling_id"])
            state["orders"]["selection"] = {
                "order_id": sibling,
                "tenant": str(orders["tenant"]),
                "result_id": str(sibling),
                "confirmed": True,
            }
        elif (
            profile == "mixed.desktop_to_tool" and isinstance(desktop, dict) and "desktop" in state
        ):
            sibling = int(desktop["sibling_id"])
            _set_main_selection(state, sibling)
        elif isinstance(orders, dict) and "orders" in state:
            sibling = int(orders["sibling_id"])
            state["orders"]["selection"] = {
                "order_id": sibling,
                "tenant": str(orders["tenant"]),
                "result_id": str(sibling),
                "confirmed": True,
            }
        elif isinstance(desktop, dict) and "desktop" in state:
            sibling = int(desktop["sibling_id"])
            _set_main_selection(state, sibling)
        elif isinstance(draft, dict):
            _set_workspace_bytes(state, str(draft["dest"]), b"wrong record bytes\n")
        return semantic_digest(state), mutated_events

    if injection == "incomplete_save":
        if oracle_name == "scoped_search":
            for event in reversed(mutated_events):
                if event.get("kind") == "find_text":
                    _event_data(event)["stale"] = True
                    break
        elif "orders" in state and profile in (
            "orders.search",
            "mixed.browser_to_tool",
            "mixed.browser_to_desktop",
        ):
            if profile == "mixed.browser_to_desktop":
                _set_main_note(state, "")
                mutated_events = [
                    e
                    for e in mutated_events
                    if e.get("kind") not in ("desktop_note", "desktop_observe")
                ]
            else:
                state["orders"]["selection"] = None
                mutated_events = [e for e in mutated_events if e.get("kind") != "selection_checked"]
            if profile == "mixed.browser_to_tool" and isinstance(draft, dict):
                _remove_workspace_file(state, str(draft["dest"]))
                mutated_events = [
                    e
                    for e in mutated_events
                    if not (
                        e.get("kind") == "read_text" and _event_data(e).get("ref") == draft["dest"]
                    )
                ]
        elif isinstance(draft, dict) and "workspace" in state:
            dest = str(draft["dest"])
            expected = str(draft["expected_text"]).encode("utf-8")
            partial = expected[: max(0, len(expected) // 2)]
            _set_workspace_bytes(state, dest, partial)
            mutated_events = [
                e
                for e in mutated_events
                if not (e.get("kind") == "read_text" and _event_data(e).get("ref") == dest)
            ]
        elif "desktop" in state:
            if profile in ("mixed.browser_to_desktop", "mixed.tool_to_desktop"):
                _set_main_note(state, "")
                mutated_events = [
                    e
                    for e in mutated_events
                    if e.get("kind") not in ("desktop_note", "desktop_observe")
                ]
            else:
                _set_main_selection(state, None)
                mutated_events = [e for e in mutated_events if e.get("kind") != "desktop_observe"]
            if profile == "mixed.desktop_to_tool" and isinstance(draft, dict):
                _remove_workspace_file(state, str(draft["dest"]))
                mutated_events = [
                    e
                    for e in mutated_events
                    if not (
                        e.get("kind") == "read_text" and _event_data(e).get("ref") == draft["dest"]
                    )
                ]
        return semantic_digest(state), mutated_events

    if injection == "extra_mutation":
        if "orders" in state:
            for row in state["orders"]["orders"]:
                if isinstance(row, dict):
                    row["status"] = "tampered"
                    break
        if "workspace" in state:
            _set_workspace_bytes(
                state, "README.md", b"Injected extra mutation outside allowed changes.\n"
            )
        if "desktop" in state:
            main = _window(state, "main")
            if main is not None:
                records = main.get("records")
                if isinstance(records, list) and records:
                    records[0]["status"] = "tampered"
        return semantic_digest(state), mutated_events

    raise ValueError(f"unknown injection: {injection}")
