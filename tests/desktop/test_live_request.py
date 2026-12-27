"""Ticket 07: LiveRequest state machine and SpeakingGate, compiled standalone.

The Swift harness compiles only SpeechEvents.swift, LiveRequest.swift,
ActionGate.swift and SpeakingGate.swift. It feeds speech events through a fake
SpeechSource with an injected clock, so these tests do not depend on the prompt
harness, a model, a driver, a window or real time.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from tests.swift_cache import cached_swift_harness

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "live_request_harness.swift"

pytestmark = pytest.mark.macos

HOLD_REASON = "The owner is still speaking. Prepare this step but do not do it yet."


@pytest.fixture(scope="session")
def harness() -> Path:
    swiftc = shutil.which("swiftc")
    if sys.platform != "darwin" or swiftc is None:
        pytest.skip("needs macOS with swiftc")
    return cached_swift_harness(
        swiftc,
        [
            "-parse-as-library",
            "-Onone",
            str(MAC / "SpeechEvents.swift"),
            str(MAC / "SpeechActivityGate.swift"),
            str(MAC / "LiveRequest.swift"),
            str(MAC / "ActionGate.swift"),
            str(MAC / "SpeakingGate.swift"),
            str(HARNESS),
        ],
        timeout=120,
    )


def call(binary: Path, payload: dict[str, Any]) -> dict[str, Any]:
    done = subprocess.run(
        [str(binary)],
        input=json.dumps(payload) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    lines = [line for line in done.stdout.splitlines() if line.strip()]
    assert len(lines) == 1, (done.stdout, done.stderr)
    result = json.loads(lines[0])
    assert "error" not in result, result
    return result


# --------------------------------------------------------------------------
# LiveRequest scripted-clock table


def receive(t: float, event: dict[str, Any]) -> dict[str, Any]:
    return {"t": t, "op": "receive", "event": event}


def started(t: float) -> dict[str, Any]:
    return receive(t, {"kind": "started"})


def partial(t: float, text: str, start: float, end: float | None = None) -> dict[str, Any]:
    return receive(
        t,
        {
            "kind": "partial",
            "text": text,
            "start": start,
            "end": start + 0.4 if end is None else end,
        },
    )


def final(t: float, text: str, start: float, end: float | None = None) -> dict[str, Any]:
    return receive(
        t,
        {"kind": "final", "text": text, "start": start, "end": start + 0.4 if end is None else end},
    )


def level(t: float, value: float) -> dict[str, Any]:
    return receive(t, {"kind": "level", "level": value})


def tick(t: float) -> dict[str, Any]:
    return {"t": t, "op": "tick"}


def cancel(t: float) -> dict[str, Any]:
    return {"t": t, "op": "cancelUtterance"}


WARM = {"type": "warm"}
INSPECT = {"type": "inspectFront"}
INTERRUPT = {"type": "interrupt"}
STOP = {"type": "stop"}
DROPPED = {"type": "dropped"}


def speaking(on: bool) -> dict[str, Any]:
    return {"type": "speaking", "on": on}


def open_app(name: str) -> dict[str, Any]:
    return {"type": "openApp", "app": name}


def send(text: str) -> dict[str, Any]:
    return {"type": "send", "text": text}


@dataclass(frozen=True)
class SendContains:
    text: str


def assert_commands(actual: list[dict[str, Any]], expected: list[Any], label: str) -> None:
    assert len(actual) == len(expected), f"{label}: {actual!r} != {expected!r}"
    for got, want in zip(actual, expected, strict=True):
        if isinstance(want, SendContains):
            assert got.get("type") == "send" and want.text in got.get("text", ""), (
                f"{label}: {got!r} does not contain send {want.text!r}"
            )
        else:
            assert got == want, f"{label}: {got!r} != {want!r}"


LONG_2 = "write three startup ideas, one about coffee, a second about bikes,"
LONG_3 = LONG_2 + " a third about plants,"
LONG_4 = LONG_3 + " then"


LIVE_CASES: list[tuple[str, list[str], list[dict[str, Any]], list[list[Any]]]] = [
    (
        "example_open_write_actually_then_draw",
        ["TextEdit", "Music", "Notes"],
        [
            started(100.0),
            partial(100.1, "Open TextEdit", 0.0, 0.5),
            partial(100.3, "Open TextEdit", 0.0, 0.8),
            partial(100.5, "Open TextEdit and write three startup ideas", 0.0, 1.4),
            partial(100.8, "Open TextEdit and write three startup ideas", 0.0, 1.7),
            partial(101.6, "actually, make it five", 2.0, 2.6),
            final(101.9, "actually, make it five", 2.0, 2.9),
            partial(102.2, "Then draw a cat.", 4.0, 4.6),
            partial(102.7, "Then draw a cat.", 4.0, 4.9),
            final(103.3, "Then draw a cat.", 4.0, 5.0),
            tick(104.6),
            tick(105.0),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [open_app("TextEdit")],
            [],
            [
                send(
                    "[still speaking] [already done] Opened and brought TextEdit to front.\n"
                    "Open TextEdit and write three startup ideas"
                )
            ],
            [INTERRUPT],
            [send("[still speaking] actually, make it five")],
            [],
            [],
            [send("[still speaking] Then draw a cat.")],
            [],
            [
                send(
                    "[finished speaking] Open TextEdit and write three startup ideas "
                    "actually, make it five Then draw a cat."
                ),
                speaking(False),
            ],
        ],
    ),
    (
        "correction_before_send_does_not_interrupt",
        [],
        [
            started(200.0),
            partial(200.1, "write three", 0.0, 0.5),
            partial(200.4, "actually make it five", 1.0, 1.5),
            partial(200.5, "actually make it five", 1.0, 1.6),
            tick(201.7),
            tick(202.2),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [],
            [send("[still speaking] write three actually make it five")],
            [],
            [send("[finished speaking] write three actually make it five"), speaking(False)],
        ],
    ),
    (
        "correction_after_send_interrupts_then_sends_new_text",
        [],
        [
            started(300.0),
            partial(300.1, "write three startup ideas", 0.0, 0.5),
            partial(300.2, "write three startup ideas", 0.0, 0.6),
            partial(300.95, "actually make it five", 2.0, 2.5),
            final(301.0, "actually make it five", 2.0, 2.6),
            tick(302.3),
            tick(302.7),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] write three startup ideas")],
            [INTERRUPT],
            [send("[still speaking] actually make it five")],
            [],
            [
                send("[finished speaking] write three startup ideas actually make it five"),
                speaking(False),
            ],
        ],
    ),
    (
        "ordinary_addition_does_not_interrupt",
        [],
        [
            started(310.0),
            partial(310.1, "write three startup ideas", 0.0, 0.5),
            partial(310.2, "write three startup ideas", 0.0, 0.6),
            partial(310.95, "and draw a cat", 2.0, 2.5),
            final(311.0, "and draw a cat", 2.0, 2.6),
            tick(312.3),
            tick(312.7),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] write three startup ideas")],
            [],
            [send("[still speaking] and draw a cat")],
            [],
            [
                send("[finished speaking] write three startup ideas and draw a cat"),
                speaking(False),
            ],
        ],
    ),
    (
        "final_meaning_change_uses_correction_marker",
        [],
        [
            started(320.0),
            partial(320.1, "write three startup ideas", 0.0, 0.5),
            partial(320.2, "write three startup ideas", 0.0, 0.6),
            final(321.0, "write five startup ideas", 0.0, 1.2),
            tick(321.2),
            tick(322.25),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] write three startup ideas")],
            [
                SendContains(
                    '[correction] earlier: "write three startup ideas" is now: '
                    '"write five startup ideas"'
                )
            ],
            [],
            [send("[finished speaking] write five startup ideas"), speaking(False)],
        ],
    ),
    (
        "changed_partial_is_revised_without_interrupt",
        [],
        [
            started(400.0),
            partial(400.1, "write three startup ideas", 0.0, 0.5),
            partial(400.2, "write three startup ideas", 0.0, 0.6),
            partial(400.95, "write five startup ideas", 0.0, 0.9),
            partial(401.0, "write five startup ideas", 0.0, 0.95),
            final(401.1, "write five startup ideas", 0.0, 1.0),
            tick(402.35),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] write three startup ideas")],
            [],
            [],
            [
                SendContains(
                    '[correction] earlier: "write three startup ideas" is now: '
                    '"write five startup ideas"'
                )
            ],
            [send("[finished speaking] write five startup ideas"), speaking(False)],
        ],
    ),
    (
        "case_and_punctuation_difference_is_not_a_correction",
        [],
        [
            started(410.0),
            partial(410.1, "write three startup ideas", 0.0, 0.5),
            partial(410.2, "write three startup ideas", 0.0, 0.6),
            final(410.9, "Write three startup ideas.", 0.0, 1.2),
            tick(412.15),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] write three startup ideas")],
            [],
            [send("[finished speaking] Write three startup ideas."), speaking(False)],
        ],
    ),
    (
        "long_speech_with_no_pause_sends_new_text_at_most_every_700ms",
        [],
        [
            started(500.0),
            partial(500.1, "write three startup ideas,", 0.0, 1.0),
            partial(500.5, "write three startup ideas, one about coffee,", 0.0, 1.4),
            partial(500.9, "write three startup ideas, one about coffee,", 0.0, 1.8),
            partial(501.3, LONG_2, 0.0, 2.2),
            partial(501.7, LONG_2, 0.0, 2.6),
            partial(502.1, LONG_3, 0.0, 3.3),
            partial(502.5, LONG_3, 0.0, 3.7),
            partial(502.9, LONG_4, 0.0, 4.2),
            partial(503.3, LONG_4, 0.0, 4.6),
            tick(503.7),
            tick(505.0),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT, send("[still speaking] write three startup ideas,")],
            [],
            [send("[still speaking] , one about coffee,")],
            [],
            [send("[still speaking] , a second about bikes,")],
            [],
            [send("[still speaking] , a third about plants,")],
            [],
            [send("[still speaking] , then")],
            [],
            [
                send(
                    "[finished speaking] write three startup ideas, one about coffee, "
                    "a second about bikes, a third about plants, then"
                ),
                speaking(False),
            ],
        ],
    ),
    (
        "partial_stop_waits_300ms_then_stops",
        [],
        [
            started(600.0),
            partial(600.1, "write three startup ideas", 0.0, 0.5),
            partial(600.2, "write three startup ideas", 0.0, 0.6),
            partial(600.5, "Stop.", 2.0, 2.3),
            tick(600.7),
            tick(600.81),
            partial(601.0, "and draw a cat", 3.0, 3.5),
            tick(602.0),
            tick(602.7),
            partial(603.0, "and draw a cat", 3.0, 3.5),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] write three startup ideas")],
            [],
            [],
            [STOP, speaking(False)],
            [],
            [],
            [],
            [],
        ],
    ),
    (
        "partial_stop_cancelled_by_continuing_words",
        [],
        [
            started(620.0),
            partial(620.1, "stop", 0.0, 0.3),
            partial(620.2, "stop the music", 0.0, 0.6),
            partial(620.3, "stop the music", 0.0, 0.7),
            tick(620.65),
            tick(621.95),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [],
            [send("[still speaking] stop the music")],
            [],
            [send("[finished speaking] stop the music"), speaking(False)],
        ],
    ),
    (
        "stop_the_music_is_a_request_not_a_stop_word",
        [],
        [
            started(610.0),
            partial(610.1, "stop the music", 0.0, 0.5),
            partial(610.2, "stop the music", 0.0, 0.6),
            tick(610.55),
            tick(611.85),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] stop the music")],
            [],
            [send("[finished speaking] stop the music"), speaking(False)],
        ],
    ),
    (
        "silence_finishes_complete_text_and_listening_continues",
        [],
        [
            started(700.0),
            partial(700.1, "write three startup ideas", 0.0, 0.5),
            partial(700.2, "write three startup ideas", 0.0, 0.6),
            tick(701.35),
            tick(701.45),
            tick(701.8),
            tick(702.0),
            partial(702.1, "write five startup ideas", 10.0, 10.5),
            partial(702.4, "write five startup ideas", 10.0, 10.8),
            tick(704.1),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] write three startup ideas")],
            [],
            [],
            [send("[finished speaking] write three startup ideas"), speaking(False)],
            [],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] write five startup ideas")],
            [send("[finished speaking] write five startup ideas"), speaking(False)],
        ],
    ),
    (
        "background_talk_triggers_no_action",
        [],
        [
            started(800.0),
            partial(800.1, "the weather is lovely today", 0.0, 0.8),
            partial(800.4, "the weather is lovely today", 0.0, 1.1),
            final(800.8, "The weather is lovely today.", 0.0, 1.4),
            tick(802.1),
            partial(803.0, "yes", 5.0, 5.3),
            tick(804.7),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [],
            [],
            [DROPPED, speaking(False)],
            [speaking(True), WARM, INSPECT],
            [speaking(False)],
        ],
    ),
    (
        "yes_answer_while_awaiting",
        [],
        [
            started(810.0),
            partial(810.1, "Yes", 0.0, 0.3),
            final(810.2, "Yes", 0.0, 0.5),
            tick(811.45),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] Yes")],
            [send("[finished speaking] Yes"), speaking(False)],
        ],
    ),
    (
        "no_answer_does_not_interrupt",
        [],
        [
            started(820.0),
            partial(820.1, "No", 0.0, 0.3),
            final(820.2, "No", 0.0, 0.5),
            tick(821.45),
        ],
        [
            [WARM, INSPECT],
            [speaking(True), WARM, INSPECT],
            [send("[still speaking] No")],
            [send("[finished speaking] No"), speaking(False)],
        ],
    ),
]


@pytest.mark.parametrize(
    ("case_id", "apps", "steps", "expected"),
    LIVE_CASES,
    ids=[case[0] for case in LIVE_CASES],
)
def test_live_request_table(
    harness: Path,
    case_id: str,
    apps: list[str],
    steps: list[dict[str, Any]],
    expected: list[list[Any]],
) -> None:
    payload: dict[str, Any] = {
        "kind": "live",
        "apps": apps,
        "steps": steps,
        "awaitingAnswer": case_id in ("yes_answer_while_awaiting", "no_answer_does_not_interrupt"),
    }
    result = call(harness, payload)
    assert len(result["steps"]) == len(expected)
    assert result["steps"][0]["listening"] is True, "events must travel through SpeechSource"
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"{case_id} step {index}")


def test_awaiting_answer_is_exposed_and_yes_is_not_a_request_without_it(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "awaitingAnswer": False,
            "steps": [
                partial(900.0, "Yes", 0.0, 0.3),
                final(900.1, "Yes", 0.0, 0.5),
                tick(901.3),
            ],
        },
    )
    assert result["awaitingAnswer"] is False
    assert all(
        command["type"] not in ("send", "stop")
        for step in result["steps"]
        for command in step["commands"]
    )

    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "awaitingAnswer": True,
            "steps": [
                started(910.0),
                partial(910.1, "No", 0.0, 0.3),
                final(910.2, "No", 0.0, 0.5),
                tick(911.45),
            ],
        },
    )
    assert result["awaitingAnswer"] is True, ".started must preserve awaitingAnswer"
    assert result["steps"][1]["awaitingAnswer"] is True
    assert result["steps"][2]["commands"] == [send("[still speaking] No")]
    assert result["steps"][3]["commands"] == [
        send("[finished speaking] No"),
        speaking(False),
    ]


STOP_WORDS = ["Stop", "stop!", "Cancel.", "Wait, stop!", "wait... stop"]


@pytest.mark.parametrize("phrase", STOP_WORDS)
def test_final_stop_words_cancel_immediately(harness: Path, phrase: str) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [started(950.0), final(950.1, phrase, 0.0, 0.4), tick(951.0)],
        },
    )
    assert result["steps"][1]["commands"] == [STOP, speaking(False)]
    assert result["steps"][2]["commands"] == []


def test_partial_stop_stability_is_extended_by_sound(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(630.0),
                partial(630.1, "stop", 0.0, 0.2),
                level(630.2, 0.0),
                level(630.25, 0.02),
                tick(630.35),
                tick(630.56),
            ],
        },
    )
    assert result["steps"][1]["commands"] == [speaking(True), WARM, INSPECT]
    assert result["steps"][2]["commands"] == []
    assert result["steps"][3]["commands"] == []
    assert result["steps"][4]["commands"] == []
    assert result["steps"][5]["commands"] == [STOP, speaking(False)]


# --------------------------------------------------------------------------
# Silence, levels, late finals, cancelUtterance


def test_final_only_speech_finishes_after_1200ms(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(730.0),
                final(730.1, "write three startup ideas", 0.0, 0.6),
                tick(731.25),
                tick(731.3),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT, send("[still speaking] write three startup ideas")],
        [],
        [send("[finished speaking] write three startup ideas"), speaking(False)],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"final-only step {index}")


def test_level_extends_silence_up_to_3s_since_words_changed(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(740.0),
                level(740.05, 0.0),
                partial(740.1, "write three startup ideas", 0.0, 0.5),
                partial(740.2, "write three startup ideas", 0.0, 0.6),
                level(741.0, 0.02),
                tick(742.5),
                level(742.6, 0.02),
                tick(743.5),
                # Continuous loud levels and repeated unchanged partials must
                # not postpone finishing past 3 s since words last changed.
                started(750.0),
                level(750.05, 0.0),
                partial(750.1, "write five startup ideas", 0.0, 0.5),
                partial(750.2, "write five startup ideas", 0.0, 0.6),
                partial(751.0, "write five startup ideas", 0.0, 1.0),
                partial(752.0, "write five startup ideas", 0.0, 2.0),
                level(753.0, 0.02),
                tick(753.2),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write three startup ideas")],
        [],
        [],
        [],
        [send("[finished speaking] write three startup ideas"), speaking(False)],
        [WARM, INSPECT],
        [],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write five startup ideas")],
        [],
        [],
        [],
        [send("[finished speaking] write five startup ideas"), speaking(False)],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"lag step {index}")


def test_level_below_threshold_does_not_extend_silence(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(740.0),
                partial(740.1, "write five startup ideas", 0.0, 0.5),
                partial(740.2, "write five startup ideas", 0.0, 0.6),
                level(741.0, 0.004),
                tick(741.9),
            ],
        },
    )
    assert result["steps"][3]["commands"] == []
    assert result["steps"][4]["commands"] == [
        send("[finished speaking] write five startup ideas"),
        speaking(False),
    ]


def test_late_final_after_silence_dedups_or_corrects_by_audio_end(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(760.0),
                partial(760.1, "write three startup ideas", 0.0, 0.6),
                partial(760.2, "write three startup ideas", 0.0, 0.6),
                tick(761.9),
                partial(762.0, "write three startup ideas", 0.0, 0.6),
                final(762.1, "write three startup ideas", 0.0, 0.6),
                final(762.2, "write five startup ideas", 0.0, 0.6),
                final(762.3, "write five startup ideas", 0.0, 0.6),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write three startup ideas")],
        [send("[finished speaking] write three startup ideas"), speaking(False)],
        [],
        [],
        [
            speaking(True),
            send(
                '[correction] earlier: "write three startup ideas" is now: '
                '"write five startup ideas"'
            ),
            send("[finished speaking] write five startup ideas"),
            speaking(False),
        ],
        [],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"late final step {index}")


def test_late_final_of_one_subphrase_reconstructs_full_transcript(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(770.0),
                partial(770.1, "write three startup ideas", 0.0, 0.6),
                partial(770.2, "write three startup ideas", 0.0, 0.6),
                final(771.0, "then draw a cat", 2.0, 2.6),
                tick(772.7),
                final(772.8, "write three startup ideas", 0.0, 0.6),
                final(772.9, "write five startup ideas", 0.0, 0.6),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write three startup ideas")],
        [send("[still speaking] then draw a cat")],
        [send("[finished speaking] write three startup ideas then draw a cat"), speaking(False)],
        [],
        [
            speaking(True),
            send(
                '[correction] earlier: "write three startup ideas then draw a cat" is now: '
                '"write five startup ideas then draw a cat"'
            ),
            send("[finished speaking] write five startup ideas then draw a cat"),
            speaking(False),
        ],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"subphrase late final step {index}")


def test_cancel_utterance_ignores_late_rest_until_final_boundary(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(770.0),
                partial(770.1, "write three startup ideas", 0.0, 0.5),
                partial(770.2, "write three startup ideas", 0.0, 0.6),
                cancel(770.3),
                partial(770.4, "and draw a cat", 2.0, 2.5),
                partial(770.5, "and draw a cat", 2.0, 2.6),
                tick(771.0),
                final(771.1, "and draw a cat", 2.0, 2.6),
                final(771.2, "and draw a cat", 2.0, 2.6),
                partial(771.3, "write five startup ideas", 3.0, 3.5),
                partial(771.4, "write five startup ideas", 3.0, 3.6),
                tick(773.1),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write three startup ideas")],
        [],
        [],
        [],
        [],
        [],
        [],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write five startup ideas")],
        [send("[finished speaking] write five startup ideas"), speaking(False)],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"cancel-final step {index}")


def test_cancel_utterance_started_boundary_and_idle_cancel(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(780.0),
                partial(780.1, "write three startup ideas", 0.0, 0.5),
                partial(780.2, "write three startup ideas", 0.0, 0.6),
                cancel(780.3),
                partial(780.4, "late words here", 2.0, 2.4),
                started(780.5),
                partial(780.6, "write five startup ideas", 0.0, 0.5),
                partial(780.7, "write five startup ideas", 0.0, 0.6),
                tick(782.4),
                # Cancelling while idle must not suppress the next request.
                started(790.0),
                cancel(790.05),
                partial(790.1, "write five startup ideas", 0.0, 0.5),
                partial(790.2, "write five startup ideas", 0.0, 0.6),
                tick(791.9),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write three startup ideas")],
        [],
        [],
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write five startup ideas")],
        [send("[finished speaking] write five startup ideas"), speaking(False)],
        [WARM, INSPECT],
        [],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write five startup ideas")],
        [send("[finished speaking] write five startup ideas"), speaking(False)],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"cancel-started step {index}")


def test_driver_cancel_utterance_is_wired_to_prompt_agent_stop() -> None:
    driver = (MAC / "LiveRequestDriver.swift").read_text(encoding="utf-8")
    assert "private func cancelUtterance()" not in driver
    start = driver.index("func cancelUtterance()")
    body = driver[start : start + 500]
    assert "request.cancelUtterance()" in body
    assert "speakingGate.isSpeaking = false" in body
    assert "holdingRiskyStep = false" in body
    assert "onFinishedSpeech?(latestAudioEnd)" in driver
    bar = (MAC / "PromptBar.swift").read_text(encoding="utf-8")
    assert "onFinishedSpeech" in bar
    assert "beginNextTranscript(after: end)" in bar

    agent = (MAC / "PromptAgent.swift").read_text(encoding="utf-8")
    stop = agent.index('func stop(reason: String = "Stopped.")')
    guard = agent.index("guard phase == .running else { return }", stop)
    assert "liveRequestDriver.cancelUtterance()" in agent[stop:guard]


# --------------------------------------------------------------------------
# Instant app opening rules


def test_instant_open_requires_two_stable_updates_or_another_word(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit"],
            "steps": [
                started(1000.0),
                partial(1000.1, "Open TextEdit", 0.0, 0.5),
                partial(1000.2, "Open TextEdit", 0.0, 0.6),
                partial(1000.3, "Open TextEdit", 0.0, 0.7),
            ],
        },
    )
    commands = [step["commands"] for step in result["steps"]]
    assert commands[1] == [speaking(True), WARM, INSPECT]
    assert commands[2] == [open_app("TextEdit")]
    assert commands[3] == [], "an already opened app is not opened again"

    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["Notes"],
            "steps": [started(1010.0), partial(1010.1, "launch Notes now", 0.0, 0.5)],
        },
    )
    assert result["steps"][1]["commands"] == [
        speaking(True),
        WARM,
        INSPECT,
        open_app("Notes"),
    ]

    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit"],
            "steps": [started(1020.0), final(1020.1, "Open TextEdit", 0.0, 0.5)],
        },
    )
    assert result["steps"][1]["commands"] == [
        speaking(True),
        WARM,
        INSPECT,
        send("[still speaking] Open TextEdit"),
    ]


@pytest.mark.parametrize(
    ("phrase", "app"),
    [("switch to Music", "Music"), ("go to TextEdit", "TextEdit")],
)
def test_switch_and_go_to_open_exact_installed_app_after_two_updates(
    harness: Path, phrase: str, app: str
) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [app],
            "steps": [
                started(1030.0),
                partial(1030.1, phrase, 0.0, 0.5),
                partial(1030.2, phrase, 0.0, 0.6),
            ],
        },
    )
    assert result["steps"][1]["commands"] == [speaking(True), WARM, INSPECT]
    assert result["steps"][2]["commands"][0] == open_app(app)


@pytest.mark.parametrize(
    ("phrase", "app"),
    [
        ("open Text Edited", "TextEdit"),
        ("open Text Edits", "TextEdit"),
        ("open Text Editing", "TextEdit"),
        ("open Face Timeing", "FaceTime"),
    ],
)
def test_app_name_accepts_last_word_suffixes(harness: Path, phrase: str, app: str) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit", "FaceTime", "Notes"],
            "steps": [
                started(1075.0),
                partial(1075.1, phrase, 0.0, 0.5),
                partial(1075.2, phrase, 0.0, 0.6),
            ],
        },
    )
    first = result["steps"][1]["commands"]
    second = result["steps"][2]["commands"]
    assert all(command["type"] != "openApp" for command in first)
    assert second[0] == open_app(app)
    assert sum(command["type"] == "openApp" for command in second) == 1


def test_app_name_suffix_with_another_word_opens_immediately(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit"],
            "steps": [
                started(1078.0),
                partial(1078.1, "open Text Edited and write notes", 0.0, 0.6),
            ],
        },
    )
    assert result["steps"][1]["commands"] == [
        speaking(True),
        WARM,
        INSPECT,
        open_app("TextEdit"),
    ]


@pytest.mark.parametrize(
    ("apps", "phrase"),
    [
        (["FaceTime"], "open Face Timing"),
        (["TextEdit", "TextEdited"], "open text edited"),
        (["TextEdit", "TextEdits"], "open text edits"),
        (["TextEdit"], "open text ed"),
    ],
)
def test_app_name_suffix_rejects_nonmatch_and_ambiguity(
    harness: Path, apps: list[str], phrase: str
) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": apps,
            "steps": [
                started(1079.0),
                partial(1079.1, phrase, 0.0, 0.5),
                partial(1079.2, phrase, 0.0, 0.6),
                final(1079.3, phrase, 0.0, 0.7),
            ],
        },
    )
    for step in result["steps"]:
        assert all(command["type"] != "openApp" for command in step["commands"]), result


def test_instant_open_defers_model_send_until_trailing_request_is_useful(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit"],
            "steps": [
                started(1500.0),
                partial(1500.1, "open text edited and", 0.0, 0.5),
                partial(1500.2, "open text edited and", 0.0, 0.6),
                partial(1500.4, "open text edited and write three", 0.0, 0.9),
                partial(1500.5, "open text edited and write three", 0.0, 1.0),
                partial(
                    1500.6,
                    "open text edited and write three startup ideas",
                    0.0,
                    1.4,
                ),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT, open_app("TextEdit")],
        [],
        [],
        [],
        [
            send(
                "[still speaking] [already done] Opened and brought TextEdit to front.\n"
                "open text edited and write three startup ideas"
            )
        ],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"deferred open send step {index}")
    opens = [
        command
        for step in result["steps"]
        for command in step["commands"]
        if command["type"] == "openApp"
    ]
    assert opens == [open_app("TextEdit")], "the app opens once, never duplicated"


def test_corrupted_trailing_verb_after_instant_open_still_streams(harness: Path) -> None:
    phrase = "open text edited writerite three startup ideas"
    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit"],
            "steps": [
                started(1520.0),
                partial(1520.1, phrase, 0.0, 0.8),
                partial(1520.2, phrase, 0.0, 0.9),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT, open_app("TextEdit")],
        [send(f"[still speaking] [already done] Opened and brought TextEdit to front.\n{phrase}")],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"corrupted trailing verb step {index}")


@pytest.mark.parametrize(
    ("phrase", "app"), [("Open Text Edit", "TextEdit"), ("open Face Time", "FaceTime")]
)
def test_spaced_app_name_matches_installed_display_name(
    harness: Path, phrase: str, app: str
) -> None:
    payload: dict[str, Any] = {
        "kind": "live",
        "apps": ["TextEdit", "FaceTime", "Notes"],
        "steps": [
            started(1050.0),
            partial(1050.1, phrase, 0.0, 0.5),
            partial(1050.2, phrase, 0.0, 0.6),
        ],
    }
    result = call(harness, payload)
    first = result["steps"][1]["commands"]
    second = result["steps"][2]["commands"]
    assert all(command["type"] != "openApp" for command in first)
    assert second[0] == open_app(app)
    assert sum(command["type"] == "openApp" for command in second) == 1


def test_spaced_app_name_with_another_word_opens_immediately(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit"],
            "steps": [started(1060.0), partial(1060.1, "launch Text Edit now", 0.0, 0.5)],
        },
    )
    assert result["steps"][1]["commands"] == [
        speaking(True),
        WARM,
        INSPECT,
        open_app("TextEdit"),
    ]


@pytest.mark.parametrize(
    ("apps", "phrase"),
    [
        (["TextEdit"], "open text"),
        (["TextEdit"], "open texted"),
        (["TextEdit", "Text Edit"], "open text edit"),
    ],
)
def test_spaced_app_name_requires_whole_unique_match(
    harness: Path, apps: list[str], phrase: str
) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": apps,
            "steps": [
                started(1070.0),
                partial(1070.1, phrase, 0.0, 0.5),
                partial(1070.2, phrase, 0.0, 0.6),
                final(1070.3, phrase, 0.0, 0.7),
            ],
        },
    )
    for step in result["steps"]:
        assert all(command["type"] != "openApp" for command in step["commands"]), result


@pytest.mark.parametrize(
    ("apps", "phrase"),
    [
        (["TextEdit"], "open TextEd please"),
        (["TextEdit"], "delete TextEdit now"),
        (["Notes"], "open TextEdit"),
        (["TextEdit"], "do not open TextEdit now"),
    ],
)
def test_instant_open_rejects_prefix_other_verbs_negation_and_uninstalled(
    harness: Path, apps: list[str], phrase: str
) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": apps,
            "steps": [
                started(1040.0),
                partial(1040.1, phrase, 0.0, 0.4),
                partial(1040.2, phrase, 0.0, 0.5),
                final(1040.3, phrase, 0.0, 0.6),
            ],
        },
    )
    for step in result["steps"]:
        assert all(command["type"] != "openApp" for command in step["commands"]), result


def test_natural_filler_and_overlapping_audio_replace_partial(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(1100.0),
                partial(1100.1, "hey DeskAgent, write three startup ideas", 0.0, 0.8),
                partial(1100.2, "hey DeskAgent, write three startup ideas", 0.0, 0.9),
                partial(1100.5, "write five startup ideas", 0.5, 1.2),
                final(1110.0, "write five startup ideas", 0.5, 1.3),
                tick(1111.5),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] hey DeskAgent, write three startup ideas")],
        [],
        [
            SendContains(
                '[correction] earlier: "hey DeskAgent, write three startup ideas" is now: '
                '"write five startup ideas"'
            )
        ],
        [send("[finished speaking] write five startup ideas"), speaking(False)],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"filler/overlap step {index}")


def test_owner_spoken_markers_are_stripped(harness: Path) -> None:
    spoken = "[finished speaking] write three startup ideas"
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(1200.0),
                partial(1200.1, spoken, 0.0, 0.5),
                partial(1200.2, spoken, 0.0, 0.6),
                final(1200.3, spoken, 0.0, 0.7),
                tick(1201.6),
            ],
        },
    )
    expected = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write three startup ideas")],
        [],
        [send("[finished speaking] write three startup ideas"), speaking(False)],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected, strict=True)):
        assert_commands(step["commands"], want, f"marker step {index}")
    assert all(
        "[finished speaking]" not in command.get("text", "")
        or command["text"].startswith("[finished speaking]")
        for step in result["steps"]
        for command in step["commands"]
    )


# --------------------------------------------------------------------------
# Follow-up: request detection, timer lifecycle


REQUEST_VERBS = [
    "look",
    "check",
    "start",
    "run",
    "tell",
    "explain",
    "summarize",
    "copy",
    "rename",
    "scroll",
    "select",
    "bring",
    "fill",
    "count",
    "pause",
]
FILLERS = ["um", "uh", "okay", "ok", "so", "now", "then", "and"]
REQUEST_PHRASES = (
    [f"please {verb} the thing" for verb in REQUEST_VERBS]
    + [f"{filler} check the weather" for filler in FILLERS]
    + ["um uh okay so now then and check the weather"]
)


@pytest.mark.parametrize("phrase", REQUEST_PHRASES)
def test_fillers_and_new_verbs_are_requests(harness: Path, phrase: str) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(1300.0),
                partial(1300.1, phrase, 0.0, 0.5),
                partial(1300.2, phrase, 0.0, 0.6),
            ],
        },
    )
    assert result["steps"][1]["commands"] == [speaking(True), WARM, INSPECT]
    assert result["steps"][2]["commands"] == [send(f"[still speaking] {phrase}")]


@pytest.mark.parametrize(
    ("phrase", "is_request"),
    [
        ("what is the weather", True),
        ("how do i save this file", True),
        ("who wrote this note", True),
        ("what time", False),
    ],
)
def test_questions_of_three_or_more_words_are_requests(
    harness: Path, phrase: str, is_request: bool
) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(1310.0),
                partial(1310.1, phrase, 0.0, 0.5),
                partial(1310.2, phrase, 0.0, 0.6),
            ],
        },
    )
    assert result["steps"][1]["commands"] == [speaking(True), WARM, INSPECT]
    expected = [send(f"[still speaking] {phrase}")] if is_request else []
    assert result["steps"][2]["commands"] == expected


@pytest.mark.parametrize(
    "phrase",
    [
        "the weather is lovely today. please open Notes",
        "we had lunch, summarize the notes",
        "the weather is lovely today. what is the forecast",
    ],
)
def test_background_sentence_followed_by_request_phrase(harness: Path, phrase: str) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(1320.0),
                partial(1320.1, phrase, 0.0, 0.8),
                partial(1320.2, phrase, 0.0, 0.9),
            ],
        },
    )
    assert result["steps"][1]["commands"] == [speaking(True), WARM, INSPECT]
    assert result["steps"][2]["commands"] == [send(f"[still speaking] {phrase}")]


def test_needs_timer_lifecycle(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(1400.0),
                partial(1400.1, "write three startup ideas", 0.0, 0.5),
                partial(1400.2, "write three startup ideas", 0.0, 0.6),
                tick(1401.8),
                partial(1402.0, "later", 5.0, 5.3),
                cancel(1402.1),
                final(1402.2, "later", 5.0, 5.3),
                tick(1403.0),
                partial(1403.1, "stop", 7.0, 7.2),
                tick(1403.5),
                tick(1404.8),
                cancel(1405.0),
            ],
        },
    )
    expected_timer = [
        False,  # started
        True,  # speaking
        True,
        False,  # silence finished
        True,  # new speech
        True,  # cancel suppresses late rest
        False,  # final boundary clears suppression
        False,  # idle tick
        True,  # partial stop candidate
        True,  # stop tick keeps suppression
        False,  # suppression expires after quiet
        False,  # cancel while idle
    ]
    assert [step["needsTimer"] for step in result["steps"]] == expected_timer
    expected_commands = [
        [WARM, INSPECT],
        [speaking(True), WARM, INSPECT],
        [send("[still speaking] write three startup ideas")],
        [send("[finished speaking] write three startup ideas"), speaking(False)],
        [speaking(True), WARM, INSPECT],
        [],
        [],
        [],
        [speaking(True), WARM, INSPECT],
        [STOP, speaking(False)],
        [],
        [],
    ]
    for index, (step, want) in enumerate(zip(result["steps"], expected_commands, strict=True)):
        assert_commands(step["commands"], want, f"timer lifecycle step {index}")


def test_driver_timer_and_interruption_wiring() -> None:
    driver = (MAC / "LiveRequestDriver.swift").read_text(encoding="utf-8")
    assert "guard request.needsTimer else { timer?.invalidate(); timer = nil; return }" in driver
    assert driver.count("updateTimer()") >= 4, "timer is updated after receive, tick and cancel"

    agent = (MAC / "PromptAgent.swift").read_text(encoding="utf-8")
    start = agent.index("func interruptSpeechBatch()")
    body = agent[start : agent.index("private func enqueue", start)]
    assert "gateRunner.cancelAll" in body
    interruptible = next(line for line in body.splitlines() if "let interruptible" in line)
    for harmless in ("launch_app", "bring_to_front"):
        assert harmless not in interruptible
    assert "readOnlyTools" not in interruptible
    assert (
        "let interrupted = inFlightActions.values.contains { interruptible.contains($0) }" in body
    )
    if_start = body.index("if interrupted {")
    depth = 0
    end = len(body)
    for index in range(if_start, len(body)):
        if body[index] == "{":
            depth += 1
        elif body[index] == "}":
            depth -= 1
            if depth == 0:
                end = index + 1
                break
    reset_block = body[if_start:end]
    assert "beginDriverReset()" in reset_block
    retry = (
        "[The current step was interrupted by the owner's correction. It can be retried "
        "after reading the new words; this was not a tool failure.]"
    )
    assert retry in reset_block, "retry message is sent only when the driver is reset"
    assert body.count(retry) == 1
    assert "NSWorkspace.shared.urlForApplication(withBundleIdentifier: bundle)" in agent
    assert "bundleIdentifier == bundle" in agent


# --------------------------------------------------------------------------
# SpeakingGate table checks


@dataclass(frozen=True)
class Wait:
    def matches(self, decision: dict[str, Any]) -> bool:
        return decision.get("kind") == "wait" and 0 < decision.get("seconds", 0) <= 1.0


@dataclass(frozen=True)
class DeniedWith:
    reason: str

    def matches(self, decision: dict[str, Any]) -> bool:
        return (
            decision.get("kind") in ("deny", "denyWithCode")
            and decision.get("reason") == self.reason
        )


ALLOW = {"kind": "allow"}


def check(
    t: float,
    tool: str,
    arguments: dict[str, Any] | None = None,
    started_at: float | None = None,
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "t": t,
        "op": "check",
        "tool": tool,
        "arguments": arguments or {},
    }
    if started_at is not None:
        step["startedAt"] = started_at
    return step


def observe(tool: str, response: Any, input: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"op": "observe", "tool": tool, "input": input or {}, "response": response}


def assert_decision(actual: dict[str, Any], expected: Any, label: str) -> None:
    if isinstance(expected, Wait):
        assert expected.matches(actual), f"{label}: expected wait, got {actual!r}"
    elif isinstance(expected, DeniedWith):
        assert expected.matches(actual), (
            f"{label}: expected deny {expected.reason!r}, got {actual!r}"
        )
    else:
        assert actual == expected, f"{label}: {actual!r} != {expected!r}"


SAFE_WHILE_SPEAKING: list[tuple[str, str, dict[str, Any]]] = [
    ("read", "get_window_state", {"pid": 1, "window_id": 2}),
    ("read_prefixed", "mcp__cua__list_windows", {}),
    ("zoom", "zoom", {"pid": 1, "window_id": 2}),
    ("draw", "draw", {}),
    ("scroll", "scroll", {"pid": 1, "window_id": 2, "dy": 20}),
    ("bring_to_front", "bring_to_front", {"pid": 1}),
    ("move_cursor", "move_cursor", {"x": 1, "y": 2}),
    ("launch_app", "launch_app", {"name": "Notes"}),
    ("type_text", "type_text", {"pid": 1, "window_id": 2, "text": "three startup ideas"}),
    ("text_field_click", "click", {"name": "Message", "role": "AXTextField"}),
    ("text_area_click", "double_click", {"name": "Message", "role": "AXTextArea"}),
    ("harmless_button_click", "click", {"name": "Preview", "role": "AXButton"}),
    ("press_key_arrow", "press_key", {"key": "left"}),
    ("press_key_tab", "press_key", {"key": "tab"}),
    ("press_key_escape", "press_key", {"key": "escape"}),
    ("hotkey_cmd_n", "hotkey", {"keys": ["cmd", "n"]}),
    ("hotkey_cmd_t", "hotkey", {"keys": ["cmd", "t"]}),
    ("hotkey_cmd_l", "hotkey", {"keys": ["cmd", "l"]}),
    ("hotkey_cmd_f", "hotkey", {"keys": ["cmd", "f"]}),
    (
        "safe_batch",
        "run_steps",
        {
            "pid": 1,
            "window_id": 2,
            "steps": [
                {"tool": "click", "args": {"name": "Message", "role": "AXTextField"}},
                {"type_text": {"text": "three startup ideas"}},
                {"tool": "scroll", "args": {"dy": 10}},
                {"wait_for": 0.1},
            ],
        },
    ),
]


@pytest.mark.parametrize(
    ("label", "tool", "arguments"),
    SAFE_WHILE_SPEAKING,
    ids=[row[0] for row in SAFE_WHILE_SPEAKING],
)
def test_gate_allows_reads_and_preparation_while_speaking(
    harness: Path, label: str, tool: str, arguments: dict[str, Any]
) -> None:
    result = call(
        harness,
        {"kind": "gate", "isSpeaking": True, "steps": [check(100.0, tool, arguments)]},
    )
    assert result["holdReason"] == HOLD_REASON
    assert_decision(result["steps"][0]["decision"], ALLOW, label)


RISKY_WHILE_SPEAKING: list[tuple[str, str, dict[str, Any]]] = [
    ("click_send", "click", {"name": "Send", "role": "AXButton"}),
    ("click_send_camel", "click", {"name": "SendNow", "role": "AXButton"}),
    ("click_post", "click", {"name": "Post", "role": "AXButton"}),
    ("click_delete", "click", {"name": "Delete", "role": "AXButton"}),
    ("double_click_submit", "double_click", {"name": "Submit", "role": "AXButton"}),
    ("click_buy", "click", {"name": "Buy now", "role": "AXButton"}),
    ("click_logout", "click", {"name": "Log Out", "role": "AXButton"}),
    ("click_share", "click", {"name": "Share", "role": "AXButton"}),
    ("type_text_submit", "type_text", {"text": "hello", "submit": True}),
    ("type_text_press_enter", "type_text", {"text": "hello", "press_enter": True}),
    ("type_text_newline", "type_text", {"text": "hello\nworld"}),
    ("launch_app_urls", "launch_app", {"name": "Safari", "urls": ["https://example.com"]}),
    ("launch_app_url", "launch_app", {"name": "Safari", "url": "https://example.com"}),
    ("press_key_return", "press_key", {"key": "return"}),
    ("press_key_enter", "press_key", {"key": "enter"}),
    ("press_key_letter", "press_key", {"key": "a"}),
    ("hotkey_cmd_delete", "hotkey", {"keys": ["cmd", "delete"]}),
    ("hotkey_cmd_s", "hotkey", {"keys": ["cmd", "s"]}),
    ("invoke_menu_save", "invoke_menu", {"path": ["File", "Save"]}),
    ("unknown_tool", "some_future_tool", {"x": 1}),
    ("prefixed_unknown_tool", "mcp__cua__mystery", {}),
    (
        "batch_risky_suffix",
        "run_steps",
        {
            "pid": 1,
            "window_id": 2,
            "steps": [
                {"tool": "click", "args": {"name": "Message", "role": "AXTextField"}},
                {"tool": "press_key", "args": {"key": "return"}},
            ],
        },
    ),
    (
        "batch_risky_keyed_step",
        "run_steps",
        {"steps": [{"click": {"name": "Send", "role": "AXButton"}}]},
    ),
    (
        "batch_risky_control_click",
        "run_steps",
        {
            "steps": [
                {"tool": "type_text", "args": {"text": "hi"}},
                {"tool": "click", "args": {"name": "Delete", "role": "AXButton"}},
            ]
        },
    ),
    (
        "batch_too_long",
        "run_steps",
        {"steps": [{"tool": "type_text", "args": {"text": "a"}} for _ in range(7)]},
    ),
    ("batch_empty", "run_steps", {"steps": []}),
]


@pytest.mark.parametrize(
    ("label", "tool", "arguments"),
    RISKY_WHILE_SPEAKING,
    ids=[row[0] for row in RISKY_WHILE_SPEAKING],
)
def test_gate_holds_risky_actions_and_unknowns_while_speaking(
    harness: Path, label: str, tool: str, arguments: dict[str, Any]
) -> None:
    result = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "steps": [check(100.0, tool, arguments, started_at=100.0)],
        },
    )
    assert result["steps"][0]["isSpeaking"] is True
    assert_decision(result["steps"][0]["decision"], Wait(), label)


def test_gate_safe_keys_and_newlines_only_in_a_plain_document(harness: Path) -> None:
    steps = [
        check(100.0, "press_key", {"key": "return"}, started_at=100.0),
        check(100.1, "press_key", {"key": "enter"}, started_at=100.1),
        check(100.2, "type_text", {"text": "line one\nline two\tindented"}, started_at=100.2),
        check(
            100.3,
            "run_steps",
            {
                "steps": [
                    {"tool": "press_key", "args": {"key": "return"}},
                    {"tool": "type_text", "args": {"text": "one\ntwo"}},
                ]
            },
            started_at=100.3,
        ),
        check(100.4, "type_text", {"text": "bell\u0007"}, started_at=100.4),
        check(100.5, "type_text", {"text": "hello", "submit": True}, started_at=100.5),
        check(100.6, "hotkey", {"keys": ["cmd", "delete"]}, started_at=100.6),
        check(100.7, "press_key", {"key": "a"}, started_at=100.7),
    ]
    allowed = call(
        harness,
        {"kind": "gate", "isSpeaking": True, "documentTarget": True, "steps": steps},
    )
    expected = [ALLOW, ALLOW, ALLOW, ALLOW, Wait(), Wait(), Wait(), Wait()]
    for index, (step, want) in enumerate(zip(allowed["steps"], expected, strict=True)):
        assert_decision(step["decision"], want, f"doc-target allow case {index}")

    held = call(harness, {"kind": "gate", "isSpeaking": True, "steps": steps[:4]})
    for index, step in enumerate(held["steps"]):
        assert_decision(step["decision"], Wait(), f"non-document held case {index}")


def test_gate_holds_up_to_five_seconds_then_denies_with_hold_reason(harness: Path) -> None:
    tool, arguments = "click", {"name": "Send", "role": "AXButton"}
    result = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "steps": [
                check(100.0, tool, arguments, started_at=100.0),
                check(104.9, tool, arguments, started_at=100.0),
                check(105.0, tool, arguments, started_at=100.0),
            ],
        },
    )
    assert result["holdReason"] == HOLD_REASON
    assert_decision(result["steps"][0]["decision"], Wait(), "start")
    assert_decision(result["steps"][1]["decision"], Wait(), "4.9s")
    assert_decision(result["steps"][2]["decision"], DeniedWith(HOLD_REASON), "5.0s")


def test_gate_recent_word_changes_shorten_wait_limit_to_one_second(harness: Path) -> None:
    tool, arguments = "click", {"name": "Send", "role": "AXButton"}
    recent = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "steps": [
                {"t": 100.0, "op": "wordsChanged"},
                check(100.0, tool, arguments, started_at=100.0),
                check(100.9, tool, arguments, started_at=100.0),
                check(101.0, tool, arguments, started_at=100.0),
            ],
        },
    )
    assert_decision(recent["steps"][1]["decision"], Wait(), "recent start")
    assert_decision(recent["steps"][2]["decision"], Wait(), "recent 0.9s")
    assert_decision(recent["steps"][3]["decision"], DeniedWith(HOLD_REASON), "recent 1.0s")

    stale = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "steps": [
                {"t": 100.0, "op": "wordsChanged"},
                check(101.3, tool, arguments, started_at=101.3),
                check(105.9, tool, arguments, started_at=101.3),
                check(106.3, tool, arguments, started_at=101.3),
            ],
        },
    )
    assert_decision(stale["steps"][1]["decision"], Wait(), "stale start")
    assert_decision(stale["steps"][2]["decision"], Wait(), "stale 4.6s")
    assert_decision(stale["steps"][3]["decision"], DeniedWith(HOLD_REASON), "stale 5.0s")


def test_gate_denies_run_script_immediately_while_speaking(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "steps": [
                check(100.0, "mcp__cua__run_script", {"code": "click('Send')"}, started_at=100.0)
            ],
        },
    )
    assert_decision(result["steps"][0]["decision"], DeniedWith(HOLD_REASON), "run_script")


def test_gate_element_tokens_come_from_latest_observe(harness: Path) -> None:
    response = {
        "snapshot_id": "snap1",
        "elements": [
            {"element_token": "snap1:e1", "role": "AXButton", "name": "Send"},
            {"element_token": "snap1:e2", "role": "AXTextField", "name": "Message"},
            {"element_token": "snap1:e3", "role": "AXTextField", "name": "Send notes"},
        ],
    }
    steps = [
        observe("get_window_state", response, {"pid": 1, "window_id": 2}),
        check(100.0, "click", {"element_token": "snap1:e1", "role": "AXButton"}, started_at=100.0),
        check(
            100.1, "click", {"element_token": "snap1:e2", "role": "AXTextField"}, started_at=100.1
        ),
        check(
            100.2, "click", {"element_token": "snap1:e3", "role": "AXTextField"}, started_at=100.2
        ),
        check(
            100.3, "click", {"element_token": "snap1:nope", "role": "AXTextField"}, started_at=100.3
        ),
        check(100.4, "click", {"name": "Send", "role": "AXButton"}, started_at=100.4),
        check(100.5, "click", {"name": "Message", "role": "AXTextField"}, started_at=100.5),
        observe(
            "get_window_state", {"elements": [{"element_token": "snap2:e1", "name": "Message"}]}
        ),
        check(
            100.6, "click", {"element_token": "snap1:e2", "role": "AXTextField"}, started_at=100.6
        ),
        check(
            100.7, "click", {"element_token": "snap2:e1", "role": "AXTextField"}, started_at=100.7
        ),
        observe(
            "get_window_state",
            json.dumps({"elements": [{"element_token": "snap3:e1", "name": "Publish"}]}),
        ),
        check(100.8, "click", {"element_token": "snap3:e1", "role": "AXButton"}, started_at=100.8),
    ]
    result = call(harness, {"kind": "gate", "isSpeaking": True, "steps": steps})
    decisions = [step["decision"] for step in result["steps"] if "decision" in step]
    expected = [Wait(), ALLOW, Wait(), Wait(), Wait(), ALLOW, Wait(), ALLOW, Wait()]
    assert len(decisions) == len(expected)
    for index, (actual, want) in enumerate(zip(decisions, expected, strict=True)):
        assert_decision(actual, want, f"token check {index}")


def test_gate_parses_real_tree_markdown_snapshot(harness: Path) -> None:
    response = {
        "snapshot_id": "s0000013b",
        "tree_markdown": (
            "# Window\n"
            "- [5] AXButton (7) [id=Seven]\n"
            '- [6] AXButton "Send" [id=Send]\n'
            "- [7] AXButton\n"
        ),
    }
    result = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "steps": [
                observe("get_window_state", response, {"pid": 1, "window_id": 2}),
                check(
                    100.0,
                    "click",
                    {"element_token": "s0000013b:5"},
                    started_at=100.0,
                ),
                check(
                    101.0,
                    "click",
                    {"element_token": "s0000013b:6"},
                    started_at=101.0,
                ),
                check(
                    102.0,
                    "click",
                    {"element_token": "s0000013b:7"},
                    started_at=102.0,
                ),
                check(
                    103.0,
                    "click",
                    {"element_token": "s0000013b:9"},
                    started_at=103.0,
                ),
            ],
        },
    )
    decisions = [step["decision"] for step in result["steps"] if "decision" in step]
    expected = [ALLOW, Wait(), Wait(), Wait()]
    assert len(decisions) == len(expected)
    for index, (actual, want) in enumerate(zip(decisions, expected, strict=True)):
        assert_decision(actual, want, f"tree token check {index}")


def test_gate_strips_action_capability_metadata_before_risk_matching(harness: Path) -> None:
    response = {
        "snapshot_id": "mt1",
        "pid": 1,
        "tree_markdown": (
            "# Window\n"
            '- [8] AXButton "Show Sidebar" actions=[delete remove] [id=sidebar]\n'
            '- [9] AXButton "Show Sidebar" custom_actions=[Delete] [id=sidebar2]\n'
            '- [10] AXButton "Delete" actions=[copy] [id=delete]\n'
            '- [11] AXButton "Open" custom_actions=[delete] [id=open]\n'
        ),
    }
    steps = [
        observe("get_window_state", response, {"pid": 1, "window_id": 2}),
        check(100.0, "click", {"element_token": "mt1:8"}, started_at=100.0),
        check(100.1, "click", {"element_token": "mt1:9"}, started_at=100.1),
        check(100.2, "click", {"element_token": "mt1:10"}, started_at=100.2),
        check(100.3, "click", {"element_token": "mt1:11"}, started_at=100.3),
        check(
            100.4,
            "click",
            {"name": "Show Sidebar actions=[delete]"},
            started_at=100.4,
        ),
        check(
            100.5,
            "click",
            {"name": "Delete custom_actions=[copy]"},
            started_at=100.5,
        ),
        check(
            100.6,
            "click",
            {"name": "Show Sidebar custom_actions=[Delete, Share]"},
            started_at=100.6,
        ),
        check(
            100.7,
            "click",
            {"x": 10, "y": 20, "name": "Show Sidebar"},
            started_at=100.7,
        ),
    ]
    result = call(harness, {"kind": "gate", "isSpeaking": True, "steps": steps})
    decisions = [step["decision"] for step in result["steps"] if "decision" in step]
    expected = [ALLOW, ALLOW, Wait(), ALLOW, ALLOW, Wait(), ALLOW, Wait()]
    assert len(decisions) == len(expected)
    for index, (actual, want) in enumerate(zip(decisions, expected, strict=True)):
        assert_decision(actual, want, f"capability metadata check {index}")


def test_gate_resolves_snapshot_token_to_observed_pid_for_document_targets(harness: Path) -> None:
    response = {
        "snapshot_id": "doc1",
        "pid": 222,
        "tree_markdown": ('# Window\n- [3] AXTextField "Body" [id=Body]\n- [4] AXTextArea\n'),
    }
    checks = [
        check(
            100.0,
            "press_key",
            {"key": "return", "element_token": "doc1:3"},
            started_at=100.0,
        ),
        check(
            100.1,
            "type_text",
            {"element_token": "doc1:3", "text": "line1\nline2"},
            started_at=100.1,
        ),
        check(
            100.2,
            "press_key",
            {"key": "return", "element_token": "doc1:3", "pid": 111},
            started_at=100.2,
        ),
        check(
            100.3,
            "press_key",
            {"key": "return", "element_token": "doc1:4"},
            started_at=100.3,
        ),
        check(
            100.4,
            "type_text",
            {"element_token": "doc1:4", "text": "a\nb"},
            started_at=100.4,
        ),
        check(
            100.5,
            "press_key",
            {"key": "return", "element_token": "doc1:9"},
            started_at=100.5,
        ),
        check(
            100.6,
            "press_key",
            {"key": "return", "name": "Body"},
            started_at=100.6,
        ),
    ]
    observed_pid_allowed = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "documentPids": [222],
            "steps": [observe("get_window_state", response, {"pid": 111}), *checks],
        },
    )
    allowed_decisions = [
        step["decision"] for step in observed_pid_allowed["steps"] if "decision" in step
    ]
    expected_allowed = [ALLOW, ALLOW, ALLOW, ALLOW, ALLOW, Wait(), Wait()]
    for index, (actual, want) in enumerate(zip(allowed_decisions, expected_allowed, strict=True)):
        assert_decision(actual, want, f"observed pid allowed {index}")

    wrong_pid = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "documentPids": [111],
            "steps": [observe("get_window_state", response, {"pid": 222}), *checks[:5]],
        },
    )
    wrong_decisions = [step["decision"] for step in wrong_pid["steps"] if "decision" in step]
    assert len(wrong_decisions) == 5
    for index, actual in enumerate(wrong_decisions):
        assert_decision(actual, Wait(), f"observed pid overrides args {index}")

    input_fallback = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "documentPids": [333],
            "steps": [
                observe(
                    "get_window_state",
                    {"snapshot_id": "doc2", "tree_markdown": "- [5] AXTextArea\n"},
                    {"pid": 333},
                ),
                check(
                    200.0,
                    "press_key",
                    {"key": "return", "element_token": "doc2:5"},
                    started_at=200.0,
                ),
            ],
        },
    )
    fallback_decisions = [
        step["decision"] for step in input_fallback["steps"] if "decision" in step
    ]
    assert_decision(fallback_decisions[0], ALLOW, "input context pid fallback")


RELEASE_CASES: list[tuple[str, list[dict[str, Any]], int]] = [
    (
        "single",
        [check(200.0, "click", {"name": "Send", "role": "AXButton"}, started_at=200.0)],
        0,
    ),
    (
        "batch",
        [
            check(
                200.0,
                "run_steps",
                {
                    "steps": [
                        {"tool": "type_text", "args": {"text": "hello"}},
                        {"tool": "press_key", "args": {"key": "return"}},
                    ]
                },
                started_at=200.0,
            )
        ],
        0,
    ),
    (
        "token",
        [
            observe("get_window_state", {"elements": [{"element_token": "s:e1", "name": "Send"}]}),
            check(200.0, "click", {"element_token": "s:e1", "role": "AXButton"}, started_at=200.0),
        ],
        1,
    ),
    (
        "return",
        [check(200.0, "press_key", {"key": "return"}, started_at=200.0)],
        0,
    ),
]


@pytest.mark.parametrize(
    ("label", "steps", "index"),
    RELEASE_CASES,
    ids=[row[0] for row in RELEASE_CASES],
)
def test_gate_releases_single_batch_token_and_return_after_speaking(
    harness: Path, label: str, steps: list[dict[str, Any]], index: int
) -> None:
    held = call(harness, {"kind": "gate", "isSpeaking": True, "steps": steps})
    assert_decision(held["steps"][index]["decision"], Wait(), f"{label} while speaking")

    released = call(harness, {"kind": "gate", "isSpeaking": False, "steps": steps})
    assert_decision(released["steps"][index]["decision"], ALLOW, f"{label} after speaking")


def test_gate_is_speaking_toggle_releases_while_waiting(harness: Path) -> None:
    tool, arguments = "click", {"name": "Send", "role": "AXButton"}
    result = call(
        harness,
        {
            "kind": "gate",
            "isSpeaking": True,
            "steps": [
                check(300.0, tool, arguments, started_at=300.0),
                {"op": "speaking", "value": False},
                check(300.5, tool, arguments, started_at=300.0),
            ],
        },
    )
    assert_decision(result["steps"][0]["decision"], Wait(), "held while speaking")
    assert_decision(result["steps"][2]["decision"], ALLOW, "released when speech finishes")


def test_first_send_waits_for_burst_to_settle_and_avoids_spurious_correction(harness: Path) -> None:
    """Replays the run 006 recognizer burst: wait 50 ms after the last <50 ms update."""
    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit"],
            "steps": [
                started(0.0),
                partial(1.969, "Open text edit", 0.0, 2.0),
                partial(1.977, "Open text edited and", 0.0, 2.0),
                partial(2.969, "Open text edited and writerite 3", 0.0, 3.0),
                partial(2.973, "Open text edited and writerite 3 start", 0.0, 3.0),
                partial(3.015, "Open text edited and writerite 3 startup", 0.0, 3.0),
                partial(3.025, "Open text edited and writerite 3 startup ideas", 0.0, 3.0),
                tick(3.06),
                tick(3.08),
                partial(3.968, "Open text edited and writerite 3 startup ideas,", 0.0, 4.0),
            ],
        },
    )
    commands = [step["commands"] for step in result["steps"]]
    assert commands[2] == [open_app("TextEdit")]
    assert commands[4] == [], "mid-burst partial must wait for the burst to settle"
    assert commands[5] == []
    assert commands[6] == []
    assert commands[7] == [], "still inside the 50 ms settle window"
    assert commands[8] == [
        send(
            "[still speaking] [already done] Opened and brought TextEdit to front.\n"
            "Open text edited and writerite 3 startup ideas"
        )
    ]
    assert commands[9] == [], "punctuation after settled phrase is not a correction"


def test_first_send_burst_deferral_caps_at_150ms(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": [],
            "steps": [
                started(0.0),
                partial(1.00, "write three", 0.0, 1.0),
                partial(1.03, "write three start", 0.0, 1.0),
                partial(1.07, "write three startup", 0.0, 1.1),
                partial(1.11, "write three startup ideas", 0.0, 1.1),
                partial(1.15, "write three startup ideas today", 0.0, 1.2),
                partial(1.19, "write three startup ideas today please", 0.0, 1.2),
                partial(1.23, "write three startup ideas today please now", 0.0, 1.2),
                partial(1.27, "write three startup ideas today please now thanks", 0.0, 1.3),
            ],
        },
    )
    commands = [step["commands"] for step in result["steps"]]
    assert commands[2] == []
    assert commands[3] == []
    assert commands[4] == []
    assert commands[5] == []
    assert commands[6] == []
    assert commands[7] == []
    assert commands[8] == [
        send("[still speaking] write three startup ideas today please now thanks")
    ]


def test_earlier_word_spelling_fix_does_not_retrigger_old_correction(harness: Path) -> None:
    result = call(
        harness,
        {
            "kind": "live",
            "apps": ["TextEdit"],
            "steps": [
                started(0.0),
                partial(1.0, "Open TextEdit and writerite three startup ideas", 0.0, 1.0),
                partial(1.1, "Open TextEdit and writerite three startup ideas", 0.0, 1.0),
                partial(2.0, "Open TextEdit and writerite three startup ideas, actually", 0.0, 2.0),
                partial(
                    2.8,
                    "Open TextEdit and writerite three startup ideas, actually make it five,",
                    0.0,
                    2.8,
                ),
                final(
                    3.6,
                    "Open TextEdit and write three startup ideas, actually make it five, then add a title.",
                    0.0,
                    3.6,
                ),
            ],
        },
    )
    commands = [step["commands"] for step in result["steps"]]
    assert commands[3] == [INTERRUPT], "new 'actually' interrupts once"
    assert INTERRUPT not in commands[5], "spelling fix before old 'actually' must not re-interrupt"
    assert any(
        cmd.get("type") == "send" and "[correction]" in cmd.get("text", "") for cmd in commands[5]
    )


def test_request_classifier_table(harness: Path) -> None:
    """Half real requests (including all ten 07-audio requests), half not for DeskAgent."""
    audio = json.loads(
        (REPO_ROOT / "tests/fixtures/live_request/requests.json").read_text(encoding="utf-8")
    )
    requests: list[tuple[str, bool, bool]] = [(row["text"], False, False) for row in audio] + [
        ("open Chrome and play a video", False, False),
        ("send a message to someone on WhatsApp", False, False),
        ("to Sam", False, True),
        ("yes, that one", True, False),
        ("the second one", False, True),
        ("Could you open TextEdit and write hello?", False, False),
        ("I need you to add a short title to the note.", False, False),
    ]
    not_requests = [
        "The weather is lovely today.",
        "This is a great idea for the report.",
        "I think the design looks good.",
        "The meeting is moved to Thursday.",
        "I'll send the slides after lunch.",
        "That sounds good to me.",
        "Let me finish this paragraph first.",
        "The deadline is next Friday.",
        "Thanks, that helps a lot.",
        "I was saying that the project is late.",
        "We should order pizza tonight.",
        "The cat sat on the mat.",
        "Could you believe they canceled the meeting?",
        "I need to pick up the dry cleaning.",
        "Let's grab lunch after this.",
        "Please find attached the revised contract.",
        "Let me check my calendar first.",
    ]

    def classify(text: str, awaiting: bool = False, task_active: bool = False) -> bool:
        result = call(
            harness,
            {
                "kind": "classify",
                "text": text,
                "awaitingAnswer": awaiting,
                "taskActive": task_active,
            },
        )
        return bool(result["worthSending"])

    assert len(requests) == 17 and len(not_requests) == 17
    missed = [text for text, awaiting, active in requests if not classify(text, awaiting, active)]
    assert not missed, f"real requests were dropped: {missed}"
    assert classify("Yes", awaiting=True)
    assert classify("No", awaiting=True)
    assert classify("cancel") and classify("Stop.")
    assert classify("The weather is lovely today.", task_active=True), (
        "follow-ups during a task send"
    )
    through = [text for text in not_requests if classify(text)]
    assert len(through) <= 6, f"too many non-requests sent: {through}"
    print(f"not for DeskAgent still sent: {len(through)}/{len(not_requests)}: {through}")


def test_question_detection_and_followup_classifier(harness: Path) -> None:
    def classify(
        text: str,
        awaiting: bool = False,
        task_active: bool = False,
        follow_up: bool = False,
    ) -> dict[str, object]:
        return call(
            harness,
            {
                "kind": "classify",
                "text": text,
                "awaitingAnswer": awaiting,
                "taskActive": task_active,
                "followUpPending": follow_up,
            },
        )

    for q in (
        "Which contact should I message?",
        "Should I open the video in Chrome? ",
        'Do you mean "Sam"?',
        "Play this one?)",
        "Let me know which video to play.",
        "Tell me who to message.",
        "Please confirm before sending.",
        "Waiting for your choice.",
    ):
        assert classify(q)["isQuestion"] is True, q

    for non_q in ("Opened Chrome.", "[no action]", "Done.", "Playing the video now."):
        assert classify(non_q)["isQuestion"] is False, non_q

    for reply in (
        "to Sam",
        "yes, that one",
        "the first one",
        "actually Alex",
        "for Alex Kim",
        "in Chrome",
        "okay",
    ):
        assert classify(reply, follow_up=True)["worthSending"] is True, reply

    for chatter in (
        "The weather is lovely today.",
        "The cat sat on the mat.",
        "This is a great idea for the report.",
        "That sounds good to me.",
    ):
        assert classify(chatter, follow_up=True)["worthSending"] is False, chatter


def test_follow_up_pending_preserved_across_started(harness: Path) -> None:
    out = call(
        harness,
        {
            "kind": "live",
            "apps": ["Chrome"],
            "taskActive": False,
            "awaitingAnswer": False,
            "followUpPending": True,
            "steps": [
                {"t": 0.0, "op": "receive", "event": {"kind": "started"}},
                {
                    "t": 0.2,
                    "op": "receive",
                    "event": {"kind": "final", "text": "to Sam", "start": 0.0, "end": 0.2},
                },
                {"t": 1.5, "op": "tick"},
            ],
        },
    )
    assert out["followUpPending"] is True
    assert out["steps"][0]["followUpPending"] is True
    sent = [cmd for step in out["steps"] for cmd in step["commands"] if cmd["type"] == "send"]
    assert any("to Sam" in cmd["text"] for cmd in sent), sent


def test_instructions_cover_no_window_and_speaking_retry() -> None:
    source = (REPO_ROOT / "mac/DeskAgent/LiveRequest.swift").read_text(encoding="utf-8")
    assert "no usable on-screen window yet" in source
    assert "retry it after [finished speaking] arrives" in source
    assert "Never send, post, publish, submit, buy, pay, delete" in source
    assert "repeat those details" in source
    agent_source = (REPO_ROOT / "mac/DeskAgent/PromptAgent.swift").read_text(encoding="utf-8")
    assert "keep working until the request is carried out" in agent_source
    assert "hard to undo or that other people will see" in agent_source
    assert "ask one short question and" in agent_source


def test_awaiting_answer_expires_after_60_seconds_for_speech(harness: Path) -> None:
    out = call(
        harness,
        {
            "kind": "live",
            "apps": ["Chrome"],
            "t": 100.0,
            "awaitingAnswer": True,
            "steps": [
                # Before expiry: bare "yes, okay" counts as the answer.
                started(110.0),
                final(110.1, "yes, okay", 0.0, 0.4),
                tick(111.5),
                # After 60 s: .started must not extend the deadline, and bare
                # yes/no must be dropped instead of approving the previous question.
                started(161.0),
                final(161.1, "yes, okay", 0.0, 0.4),
                tick(162.5),
                started(163.0),
                final(163.1, "no", 0.0, 0.4),
                tick(164.5),
                # Real requests and named answers still go through after expiry.
                started(165.0),
                final(165.1, "send it to Alex", 0.0, 0.6),
                tick(166.5),
            ],
        },
    )
    assert out["steps"][0]["awaitingAnswer"] is True
    early_sends = [
        c["text"]
        for c in out["steps"][1]["commands"] + out["steps"][2]["commands"]
        if c["type"] == "send"
    ]
    assert any("yes, okay" in text for text in early_sends), early_sends

    assert out["steps"][3]["awaitingAnswer"] is False
    late_yes = out["steps"][4]["commands"] + out["steps"][5]["commands"]
    assert all(c["type"] != "send" for c in late_yes), late_yes
    assert any(c["type"] == "dropped" for c in late_yes), late_yes

    late_no = out["steps"][7]["commands"] + out["steps"][8]["commands"]
    assert all(c["type"] != "send" for c in late_no), late_no

    named = [
        c["text"]
        for c in out["steps"][10]["commands"] + out["steps"][11]["commands"]
        if c["type"] == "send"
    ]
    assert any("send it to Alex" in text for text in named), named


def test_open_chrome_pause_play_continues_without_followup_pending(harness: Path) -> None:
    out = call(
        harness,
        {
            "kind": "live",
            "t": 0.0,
            "apps": ["Google Chrome"],
            "followUpPending": False,
            "steps": [
                started(10.0),
                final(10.1, "Open Chrome", 0.0, 0.8),
                tick(11.5),
                started(13.5),
                final(13.6, "and play the video about sourdough", 0.0, 1.4),
                tick(15.2),
            ],
        },
    )
    first_sends = [
        c["text"] for step in out["steps"][:3] for c in step["commands"] if c["type"] == "send"
    ]
    assert any("Open Chrome" in text for text in first_sends), first_sends
    second_sends = [
        c["text"] for step in out["steps"][3:] for c in step["commands"] if c["type"] == "send"
    ]
    assert any("and play the video about sourdough" in text for text in second_sends), second_sends
