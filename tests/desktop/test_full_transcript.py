"""Multi-line live transcript and speech-triggered unfolding of the panel.

These tests compile the real panel sources with
``tests/fixtures/full_transcript_harness.swift`` and assert on what the harness
observes. They open no window and use no microphone.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from tests.swift_cache import cached_swift_harness, require_swiftc

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "full_transcript_harness.swift"

BESIDE_MIC = "205"
FULL = "240"
WIDTHS = (BESIDE_MIC, FULL)
MAX_VISIBLE_LINES = 11

STATES = (
    "ready",
    "listening",
    "working",
    "workingWhileListening",
    "needsAnswer",
    "done",
    "problem",
    "paused",
    "collapsedMicOn",
    "collapsedMicOff",
)
COLLAPSED = ("collapsedMicOn", "collapsedMicOff")
NO_PLACEHOLDER_STATES = ("ready", "working", "needsAnswer", "done", "problem", "paused")


def _run(*arguments: str) -> dict[str, Any]:
    swiftc = require_swiftc()
    binary = cached_swift_harness(
        swiftc,
        [
            "-parse-as-library",
            "-Onone",
            str(MAC / "SpeechEvents.swift"),
            str(MAC / "SpeechActivityGate.swift"),
            str(MAC / "PanelVoice.swift"),
            str(MAC / "PanelPlacement.swift"),
            str(MAC / "TaskControls.swift"),
            str(MAC / "PanelView.swift"),
            str(HARNESS),
        ],
        timeout=240,
    )
    proc = subprocess.run([str(binary), *arguments], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    result: dict[str, Any] = json.loads(proc.stdout)
    return result


@pytest.fixture(scope="module")
def layout() -> dict[str, Any]:
    return _run("layout")


@pytest.fixture(scope="module")
def visibility() -> dict[str, Any]:
    return _run("visibility")


# Transcript height and scrolling


@pytest.mark.macos
def test_layout_constants(layout: dict[str, Any]) -> None:
    line = layout["lines"][0][FULL]["height"]
    assert layout["widths"] == [205, 240]
    assert layout["fontSize"] == 13
    assert layout["maxVisibleLines"] == MAX_VISIBLE_LINES
    assert layout["lineHeight"] == line
    assert layout["maxHeight"] == line * MAX_VISIBLE_LINES
    assert layout["maxHeight"] % line == 0


@pytest.mark.macos
def test_empty_and_short_transcripts_do_not_scroll(layout: dict[str, Any]) -> None:
    max_height = layout["maxHeight"]
    for width in WIDTHS:
        empty = layout["empty"][width]
        assert empty["height"] == 0 and empty["needsScroll"] is False
        short = layout["short"][width]
        assert 0 < short["height"] <= max_height and short["needsScroll"] is False


@pytest.mark.macos
def test_narrow_width_is_taller_and_scrolls_first(layout: dict[str, Any]) -> None:
    max_height = layout["maxHeight"]
    rows = layout["words"]
    assert all(row[BESIDE_MIC]["height"] >= row[FULL]["height"] for row in rows)
    only_narrow_scrolls = [
        row for row in rows if row[BESIDE_MIC]["needsScroll"] and not row[FULL]["needsScroll"]
    ]
    assert only_narrow_scrolls, "no text length scrolls beside the mic but fits at full width"
    row = only_narrow_scrolls[0]
    assert row[FULL]["height"] <= max_height < row[BESIDE_MIC]["height"]


@pytest.mark.macos
@pytest.mark.parametrize("sweep", ["words", "lines", "guessWords"])
def test_needs_scroll_exactly_past_the_cap(layout: dict[str, Any], sweep: str) -> None:
    max_height = layout["maxHeight"]
    for width in WIDTHS:
        measured = [row[width] for row in layout[sweep]]
        heights = [m["height"] for m in measured]
        assert heights == sorted(heights)
        assert heights[0] <= max_height < heights[-1], "sweep does not cross the cap"
        for m in measured:
            assert m["needsScroll"] is (m["height"] > max_height), m


@pytest.mark.macos
def test_guess_text_is_italic_and_counted(layout: dict[str, Any]) -> None:
    assert layout["runs"] == [
        {"text": "Open Notes ", "italic": False, "size": 13},
        {"text": "and write", "italic": True, "size": 13},
    ]
    for width in WIDTHS:
        assert layout["guessWords"][0][width]["height"] > layout["empty"][width]["height"]
        settled = layout["settledShort"][width]
        with_guess = layout["settledShortLongGuess"][width]
        assert settled["needsScroll"] is False
        assert with_guess["needsScroll"] is True
        assert with_guess["height"] > settled["height"]


@pytest.mark.macos
@pytest.mark.parametrize("sweep", ["words", "lines", "guessWords"])
def test_swiftui_height_matches_the_measured_height(layout: dict[str, Any], sweep: str) -> None:
    # One line of slack: AppKit measurement and SwiftUI layout round differently.
    line = layout["lines"][0][FULL]["height"]
    max_height = layout["maxHeight"]
    for width in WIDTHS:
        measured = [row[width] for row in layout[sweep]]
        worst = max(measured, key=lambda m: abs(m["natural"] - m["height"]))
        gap = worst["natural"] - worst["height"]
        print(f"{sweep} at {width}: worst SwiftUI - AppKit = {gap:+.1f} pt in {worst}")
        assert abs(gap) <= line, worst
        for m in measured:
            if m["needsScroll"]:
                # Capped at 11 full lines with content that fills it: no blank band.
                assert m["visible"] == pytest.approx(max_height, abs=0.5), m
                assert m["natural"] >= max_height - line, m
            else:
                # Uncapped, so nothing is clipped and it barely exceeds the cap.
                assert m["visible"] == pytest.approx(m["natural"], abs=0.5), m
                assert m["natural"] <= max_height + line, m


@pytest.mark.macos
def test_snapshot_samples(layout: dict[str, Any]) -> None:
    samples = layout["samples"]
    assert set(samples) == {
        "listening-wrapped",
        "listening-long",
        "working-while-listening-long",
        "needs-an-answer-while-listening",
    }
    for name, sample in samples.items():
        assert sample["listening"] and sample["hasReal"], name
        assert sample["visibleCount"] == 1, name
    max_height = layout["maxHeight"]
    assert samples["listening-long"][BESIDE_MIC]["height"] > max_height
    assert samples["listening-long"][BESIDE_MIC]["needsScroll"] is True
    one_line = layout["lines"][0][BESIDE_MIC]["height"]
    assert one_line < samples["listening-wrapped"][BESIDE_MIC]["height"] <= max_height


# Speech hold timing


def _step(
    t: float, op: str, listening: bool = True, text: bool = True, **extra: Any
) -> dict[str, Any]:
    return {"t": t, "op": op, "listening": listening, "hasText": text, **extra}


def _hold(*steps: dict[str, Any]) -> list[dict[str, Any]]:
    reply = _run("hold", json.dumps(steps))
    assert reply["duration"] == 4.0
    results: list[dict[str, Any]] = reply["results"]
    return results


def _inactive(result: dict[str, Any]) -> bool:
    return result["active"] is False and result["remaining"] is None


@pytest.mark.macos
def test_hold_ignores_events_without_listening_words() -> None:
    results = _hold(
        _step(0, "observe"),
        _step(1, "started"),
        _step(2, "level", level=1.0),
        _step(3, "partial", listening=False),
        _step(4, "final", listening=False),
        _step(5, "partial", text=False),
        _step(6, "final", text=False),
    )
    for result in results:
        assert _inactive(result) and result["expiresAt"] is None
        assert result["became"] in (None, False)


@pytest.mark.macos
@pytest.mark.parametrize("op", ["partial", "final"])
def test_hold_lasts_four_seconds(op: str) -> None:
    start, late, expired, again = _hold(
        _step(100, op),
        _step(103.99, "observe"),
        _step(104, "observe"),
        _step(110, "partial"),
    )
    assert start["became"] is True and start["active"] is True
    assert start["remaining"] == pytest.approx(4.0) and start["expiresAt"] == 104
    assert late["active"] is True and late["remaining"] == pytest.approx(0.01)
    assert _inactive(expired)
    assert again["became"] is True and again["expiresAt"] == 114


@pytest.mark.macos
def test_later_words_extend_the_hold_without_a_new_signal() -> None:
    _, partial, final, old_expiry, late, expired = _hold(
        _step(0, "partial"),
        _step(2, "partial"),
        _step(3, "final"),
        _step(4, "observe"),
        _step(6.99, "observe"),
        _step(7, "observe"),
    )
    assert partial["became"] is False and partial["expiresAt"] == 6
    assert final["became"] is False and final["expiresAt"] == 7
    assert old_expiry["active"] is True
    assert late["active"] is True
    assert _inactive(expired)


@pytest.mark.macos
def test_blank_or_whitespace_guess_does_not_start_or_extend_hold() -> None:
    empty_start, ws_start, real, empty_ext, ws_ext, real_ext, expired = _hold(
        {"t": 0, "op": "partial", "listening": True, "hasText": True, "text": ""},
        {"t": 1, "op": "final", "listening": True, "hasText": True, "text": "  \n\t "},
        {"t": 2, "op": "partial", "listening": True, "hasText": True, "text": " notes "},
        {"t": 4, "op": "partial", "listening": True, "hasText": True, "text": ""},
        {"t": 5, "op": "final", "listening": True, "hasText": True, "text": "   \n"},
        {"t": 5.5, "op": "final", "listening": True, "hasText": True, "text": "done"},
        {"t": 9.5, "op": "observe"},
    )
    assert _inactive(empty_start) and empty_start["became"] is False
    assert _inactive(ws_start) and ws_start["became"] is False
    assert real["became"] is True and real["expiresAt"] == 6
    assert empty_ext["became"] is False and empty_ext["expiresAt"] == 6
    assert ws_ext["became"] is False and ws_ext["expiresAt"] == 6
    assert real_ext["became"] is False and real_ext["expiresAt"] == 9.5
    assert _inactive(expired)


@pytest.mark.macos
def test_level_and_started_do_not_extend_the_hold() -> None:
    results = _hold(
        _step(0, "partial"),
        _step(2, "level", level=1.0),
        _step(3, "started"),
        _step(3.5, "partial", text=False),
        _step(3.6, "final", listening=False),
        _step(4, "observe"),
    )
    assert [r["expiresAt"] for r in results[:-1]] == [4] * 5
    assert _inactive(results[-1])


@pytest.mark.macos
@pytest.mark.parametrize(
    "clear",
    [
        _step(1, "reset"),
        *(
            _step(1, "ended", listening=False, reason=reason)
            for reason in (
                "stopped",
                "silence",
                "locked",
                "sleep",
                "quit",
                "denied",
                "unavailable",
                "deviceLost",
                "failed",
            )
        ),
    ],
    ids=lambda step: step.get("reason", step["op"]),
)
def test_end_and_reset_clear_the_hold_at_once(clear: dict[str, Any]) -> None:
    _, cleared, again = _hold(_step(0, "partial"), clear, _step(2, "partial"))
    assert _inactive(cleared) and cleared["expiresAt"] is None
    assert again["became"] is True


def _follow_up_case(**overrides: Any) -> dict[str, Any]:
    case: dict[str, Any] = {
        "holdRemaining": None,
        "unfoldedBySpeech": True,
        "panelVisible": True,
        "isCollapsed": False,
        "ownerExpanded": False,
        "asking": False,
        "dragOverride": False,
        "canFoldWhenDragged": False,
        "fastTimerRunning": False,
    }
    case.update(overrides)
    return case


@pytest.mark.macos
def test_speech_hold_follow_up_delay() -> None:
    cases = [
        _follow_up_case(holdRemaining=1.5, unfoldedBySpeech=False, ownerExpanded=True),
        _follow_up_case(holdRemaining=0.0),
        _follow_up_case(holdRemaining=None),
        _follow_up_case(unfoldedBySpeech=False),
        _follow_up_case(holdRemaining=2.0, panelVisible=False),
        _follow_up_case(isCollapsed=True),
        _follow_up_case(ownerExpanded=True),
        _follow_up_case(asking=True),
        _follow_up_case(dragOverride=True, canFoldWhenDragged=False),
        _follow_up_case(dragOverride=True, canFoldWhenDragged=True),
        _follow_up_case(fastTimerRunning=True),
    ]
    reply = _run("followUp", json.dumps(cases))
    assert reply["retryInterval"] == 0.25
    assert reply["results"] == [1.5, 0.25, 0.25, None, None, None, None, None, None, 0.25, None]


def _unfolded_case(**overrides: Any) -> dict[str, Any]:
    case: dict[str, Any] = {
        "current": False,
        "planCollapsed": False,
        "holding": False,
        "hoverExpanded": False,
        "ownerOrAsking": False,
        "dragOverride": False,
        "hasDraggedReturnOrigin": False,
    }
    case.update(overrides)
    return case


@pytest.mark.macos
def test_unfolded_by_speech_state_transitions() -> None:
    cases = [
        # Already open panel kept open by speech should retry if fold is later blocked.
        _unfolded_case(holding=True),
        # Hover-expanded panel stays false while still hovered, then flips once hover clears.
        _unfolded_case(holding=True, hoverExpanded=True),
        _unfolded_case(current=False, holding=True, hoverExpanded=False),
        # Folding clears the flag.
        _unfolded_case(current=True, planCollapsed=True, holding=False),
        # Owner takeover or asking card clears it even while holding.
        _unfolded_case(current=True, holding=True, ownerOrAsking=True),
        # Dragged panel already open stays un-flagged; dragged icon unfolded by speech keeps it.
        _unfolded_case(current=True, holding=True, dragOverride=True, hasDraggedReturnOrigin=False),
        _unfolded_case(current=False, holding=True, dragOverride=True, hasDraggedReturnOrigin=True),
        # Without holding, current flag is preserved until fold/reset.
        _unfolded_case(current=True, holding=False),
        _unfolded_case(current=False, holding=False),
    ]
    reply = _run("unfoldedState", json.dumps(cases))
    assert reply["results"] == [True, False, True, False, False, False, True, True, False]


@pytest.mark.macos
def test_click_guard_growth_during_pointer_action() -> None:
    steps = [
        # Growing outside a pointer action does not enable click-through.
        {"op": "resize", "currentHeight": 46, "newHeight": 120},
        # Pointer action starts without needing click-through.
        {"op": "action", "value": True},
        # Shrinking does not trip click-through.
        {"op": "resize", "currentHeight": 120, "newHeight": 80},
        # Growing during action enables click-through.
        {"op": "resize", "currentHeight": 80, "newHeight": 160},
        # Overlapping action changes caller ignore flag to false; growth guard keeps click-through on.
        {"op": "ignores", "value": False},
        # Last action ends: growth guard clears and restores caller flag (false).
        {"op": "action", "value": False},
        # Next action starts clean; if caller still wants ignore, ending preserves ignores=true.
        {"op": "action", "value": True},
        {"op": "ignores", "value": True},
        {"op": "resize", "currentHeight": 160, "newHeight": 200},
        {"op": "action", "value": False},
    ]
    reply = _run("clickGuard", json.dumps(steps))
    assert [r["effective"] for r in reply["results"]] == [
        False,
        False,
        False,
        True,
        True,
        False,
        False,
        True,
        True,
        True,
    ]
    assert reply["results"][5]["grewDuringAction"] is False
    assert reply["results"][6]["grewDuringAction"] is False
    assert reply["results"][9]["grewDuringAction"] is False


@pytest.mark.macos
def test_resized_frame_keeps_bottom_on_visible_screen() -> None:
    cases = [
        # Fits above the bottom visible edge (AppKit minY=25): top edge stays at 600.
        {"current": [100, 400, 264, 200], "width": 264, "height": 260, "visibleMinY": 25},
        # Would grow below Dock (600 - 300 = 300 < 350): clamps bottom to 350.
        {"current": [100, 400, 264, 200], "width": 264, "height": 300, "visibleMinY": 350},
        # Unknown screen visibleMinY: top edge stays at 600.
        {"current": [100, 400, 264, 200], "width": 264, "height": 650, "visibleMinY": None},
        # Shrinking keeps top edge fixed.
        {"current": [100, 400, 264, 200], "width": 264, "height": 100, "visibleMinY": 25},
        # Parked beside the Dock, below the visible bottom: a resize never pushes it up.
        {"current": [100, 10, 264, 300], "width": 264, "height": 280, "visibleMinY": 70},
        {"current": [100, 10, 264, 300], "width": 264, "height": 340, "visibleMinY": 70},
    ]
    reply = _run("resizedFrame", json.dumps(cases))
    assert reply["results"] == [
        [100, 340, 264, 260],
        [100, 350, 264, 300],
        [100, -50, 264, 650],
        [100, 500, 264, 100],
        [100, 30, 264, 280],
        [100, 10, 264, 340],
    ]


# Which rows show the transcript


def _count(row: dict[str, Any]) -> int:
    return int(row["main"]) + int(row["secondary"] is not None)


@pytest.mark.macos
def test_transcript_row_matrix(visibility: dict[str, Any]) -> None:
    rows = visibility["matrix"]
    assert len(rows) == len(STATES) * 2 * 2 * 4
    assert {row["state"] for row in rows} == set(STATES)
    for row in rows:
        state, kind = row["state"], row["kind"]
        assert row["hasReal"] is (kind == "real"), row
        if state in COLLAPSED:
            assert _count(row) == 0, row
            continue
        if kind == "real" and row["listening"]:
            assert _count(row) == 1, row
        if state != "listening":
            assert row["main"] is False, row
        if state == "ready":
            # Keep the last spoken words visible after the mic stops while input is open.
            expected = (
                "Open Notes"
                if (row["inputActive"] or row["listening"]) and kind == "real"
                else None
            )
            assert row["secondary"] == expected, row
            if expected is not None:
                assert row["secondaryStyle"] is False, row
            continue
        if state in NO_PLACEHOLDER_STATES and (kind != "real" or not row["listening"]):
            assert row["secondary"] is None, row
        if state == "listening":
            # The top row is the transcript until the text field takes its place.
            assert row["main"] is (not row["inputActive"]), row
            expected = "Open Notes" if row["inputActive"] and kind == "real" else None
            assert row["secondary"] == expected, row
        if state == "workingWhileListening":
            if row["inputActive"] and kind != "real":
                assert _count(row) == 0, row
            if not row["inputActive"] and kind in ("real", "placeholder"):
                assert _count(row) == 1, row


@pytest.mark.macos
def test_live_presentation(visibility: dict[str, Any]) -> None:
    rows = visibility["live"]
    assert len(rows) == len(STATES) * 2 * 2 * 2
    for row in rows:
        state, has_text = row["state"], row["hasText"]
        assert row["presentationListening"] is row["listening"], row
        waits = state in ("listening", "workingWhileListening")
        assert row["placeholder"] is (waits and not has_text), row
        assert row["hasReal"] is has_text, row
        if not has_text:
            expected = "Listening — speak now…" if waits else None
        elif state == "workingWhileListening":
            expected = "“Open Notes”"
        else:
            expected = "Open Notes"
        assert row["transcript"] == expected, row
        if state in ("needsAnswer", "done", "problem", "paused"):
            assert row["message"], row
        if state == "needsAnswer":
            assert row["message"] == "Which folder?"
        if state in COLLAPSED:
            assert _count(row) == 0, row
        elif state == "ready" and has_text and (row["listening"] or row["inputActive"]):
            assert _count(row) == 1, row
            assert row["secondary"] == "Open Notes", row
            assert row["secondaryStyle"] is False, row
        elif has_text and row["listening"]:
            assert _count(row) == 1, row
        elif state in NO_PLACEHOLDER_STATES:
            assert _count(row) == 0, row


# Folding and unfolding with the hold

FULL_SCREEN = [0, 0, 1440, 900]
EXPANDED = [1160, 33, 264, 200]
LEFT_EXPANDED = [16, 33, 264, 200]
FOLDED = [1374, 33, 50, 46]


def _case(current: list[int], collapsed: bool, hold: bool, **extra: Any) -> dict[str, Any]:
    return {
        "target": FULL_SCREEN,
        "current": current,
        "collapsed": collapsed,
        "hold": hold,
        "now": 100,
        **extra,
    }


def _plan(*cases: dict[str, Any]) -> list[dict[str, Any]]:
    reply = _run("placement", json.dumps(cases))
    assert reply["moveInterval"] == 2.0
    results: list[dict[str, Any]] = reply["results"]
    return results


@pytest.mark.macos
def test_fold_unfold_and_refold() -> None:
    folds, unfolds, refolds, cooling = _plan(
        _case(EXPANDED, collapsed=False, hold=False),
        # Unfolding is not held back by a move just made.
        _case(FOLDED, collapsed=True, hold=True, lastMoveAt=99.9),
        _case(EXPANDED, collapsed=False, hold=False, lastMoveAt=98),
        _case(EXPANDED, collapsed=False, hold=False, lastMoveAt=98.1),
    )
    assert folds["frame"] == FOLDED and folds["collapsed"] is True
    assert unfolds["frame"] == EXPANDED and unfolds["collapsed"] is False
    assert refolds["frame"] == FOLDED and refolds["collapsed"] is True
    assert cooling["frame"] is None and cooling["collapsed"] is False


@pytest.mark.macos
def test_dragged_panel_unfolds_clamped_and_returns_to_origin() -> None:
    near_right, near_bottom, refolds, blocked_ptr, blocked_typing, already_open = _plan(
        _case([1400, 33, 50, 46], collapsed=True, hold=True, drag=True, speechHoldOnly=True),
        _case([500, 840, 50, 46], collapsed=True, hold=True, drag=True, speechHoldOnly=True),
        _case(
            [1176, 33, 264, 200],
            collapsed=False,
            hold=False,
            drag=True,
            returnToCollapsedOrigin=[1400, 33],
        ),
        _case(
            [1176, 33, 264, 200],
            collapsed=False,
            hold=False,
            drag=True,
            pointer=[1200, 100],
            returnToCollapsedOrigin=[1400, 33],
        ),
        _case(
            [1176, 33, 264, 200],
            collapsed=False,
            hold=False,
            drag=True,
            typing=True,
            returnToCollapsedOrigin=[1400, 33],
        ),
        _case([500, 300, 264, 200], collapsed=False, hold=False, drag=True),
    )
    assert near_right["frame"] == [1176, 33, 264, 200] and near_right["collapsed"] is False
    assert near_bottom["frame"] == [500, 700, 264, 200] and near_bottom["collapsed"] is False
    assert refolds["frame"] == [1400, 33, 50, 46] and refolds["collapsed"] is True
    assert blocked_ptr["frame"] is None and blocked_ptr["collapsed"] is False
    assert blocked_typing["frame"] is None and blocked_typing["collapsed"] is False
    assert already_open["frame"] is None and already_open["collapsed"] is False


@pytest.mark.macos
def test_dragged_icon_opens_in_place_without_speech() -> None:
    hovered, owner_open, hovered_mid_speech = _plan(
        _case([1374, 33, 50, 46], collapsed=True, hold=False, drag=True, hovered=True),
        _case([1374, 33, 50, 46], collapsed=True, hold=True, drag=True),
        _case(
            [1374, 33, 50, 46],
            collapsed=True,
            hold=True,
            drag=True,
            hovered=True,
            speechHoldOnly=True,
        ),
    )
    for plan in (hovered, owner_open, hovered_mid_speech):
        assert plan["frame"] == [1374, 33, 264, 200] and plan["collapsed"] is False


@pytest.mark.macos
def test_dragged_panel_clamps_on_its_own_display() -> None:
    displays = [
        {"frame": [0, 0, 1440, 900], "visibleFrame": [0, 25, 1440, 875]},
        {"frame": [1440, 0, 1440, 900], "visibleFrame": [1440, 25, 1440, 875]},
    ]
    (unfolds,) = _plan(
        _case(
            [2840, 33, 50, 46],
            collapsed=True,
            hold=True,
            drag=True,
            speechHoldOnly=True,
            displays=displays,
        )
    )
    assert unfolds["frame"] == [2616, 33, 264, 200]
    assert unfolds["displayIndex"] == 1
    assert unfolds["collapsed"] is False


@pytest.mark.macos
def test_speech_only_hold_keeps_current_side_and_display() -> None:
    right_window = [1000, 100, 420, 500]
    displays = [
        {"frame": [0, 0, 1440, 900], "visibleFrame": [0, 25, 1440, 875]},
        {"frame": [1440, 0, 1440, 900], "visibleFrame": [1440, 25, 1440, 875]},
    ]
    stays_right, owner_moves, unfolds_collapsed, stays_display = _plan(
        _case(
            EXPANDED,
            collapsed=False,
            hold=True,
            speechHoldOnly=True,
            target=right_window,
            lastMoveAt=90,
        ),
        _case(
            EXPANDED,
            collapsed=False,
            hold=True,
            speechHoldOnly=False,
            target=right_window,
            lastMoveAt=90,
        ),
        _case(
            FOLDED,
            collapsed=True,
            hold=True,
            speechHoldOnly=True,
            target=right_window,
            lastMoveAt=99.9,
        ),
        _case(
            [2600, 33, 264, 200],
            collapsed=False,
            hold=True,
            speechHoldOnly=True,
            target=right_window,
            displays=displays,
        ),
    )
    assert stays_right == {"frame": None, "collapsed": False, "side": "right", "displayIndex": 0}
    assert owner_moves["frame"] == LEFT_EXPANDED and owner_moves["side"] == "left"
    assert unfolds_collapsed["frame"] == LEFT_EXPANDED and unfolds_collapsed["collapsed"] is False
    assert stays_display == {"frame": None, "collapsed": False, "side": "right", "displayIndex": 1}


@pytest.mark.macos
def test_expired_hold_leaves_panel_under_pointer_or_while_typing() -> None:
    pointed, typing = _plan(
        _case(EXPANDED, collapsed=False, hold=False, pointer=[1200, 100]),
        _case(EXPANDED, collapsed=False, hold=False, typing=True),
    )
    assert pointed["frame"] is None and pointed["collapsed"] is False
    assert typing["frame"] is None and typing["collapsed"] is False
