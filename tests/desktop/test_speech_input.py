"""Ticket 06 speech input: transcript assembly and stopping against a fake SpeechSource.

These tests compile ``SpeechEvents.swift``, ``PanelVoice.swift`` and
``SpeechInput.swift`` with the stubs in ``tests/fixtures/speech_harness.swift``.
They use only FakeSpeechSource: no microphone, no speech recognition, no window.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "speech_harness.swift"

END_REASONS = [
    "stopped",
    "silence",
    "locked",
    "sleep",
    "quit",
    "denied",
    "unavailable",
    "deviceLost",
    "failed",
]
END_STATUS = {
    "stopped": None,
    "silence": None,
    "locked": None,
    "sleep": None,
    "quit": None,
    "denied": "Microphone access is off.",
    "unavailable": "Speech is unavailable for this language.",
    "deviceLost": "Microphone changed. Tap the mic to resume.",
    "failed": "Speech stopped. Tap the mic to try again.",
}


def _event(kind: str, **fields: Any) -> dict[str, Any]:
    return {"type": kind, **fields}


class Harness:
    """One speech harness process; every command is synchronous on the main thread."""

    def __init__(self, binary: Path) -> None:
        self.process = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def send(self, cmd: str, **fields: Any) -> dict[str, Any]:
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.write(json.dumps({"cmd": cmd, **fields}) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            _, error = self.process.communicate(timeout=5)
            raise AssertionError(f"speech harness exited early: {error}")
        reply: dict[str, Any] = json.loads(line)
        assert reply.get("ok") is True, reply
        return reply

    def state(self) -> dict[str, Any]:
        state: dict[str, Any] = self.send("state")["state"]
        return state

    def close(self) -> None:
        if self.process.stdin is not None:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        for stream in (self.process.stdout, self.process.stderr):
            if stream is not None:
                stream.close()


@pytest.fixture(scope="session")
def harness_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    swiftc = shutil.which("swiftc")
    if sys.platform != "darwin" or swiftc is None:
        pytest.skip("needs macOS with swiftc")
    binary = tmp_path_factory.mktemp("speech-harness") / "harness"
    built = subprocess.run(
        [
            swiftc,
            "-parse-as-library",
            "-Onone",
            str(MAC / "SpeechEvents.swift"),
            str(MAC / "SpeechActivityGate.swift"),
            str(MAC / "PanelVoice.swift"),
            str(MAC / "SpeechInput.swift"),
            str(HARNESS),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert built.returncode == 0, built.stderr
    return binary


@pytest.fixture
def harness(harness_binary: Path) -> Iterator[Harness]:
    instance = Harness(harness_binary)
    try:
        yield instance
    finally:
        instance.close()


def _started(harness: Harness) -> dict[str, Any]:
    state: dict[str, Any] = harness.send("start")["state"]
    assert state["startCalls"] == 1
    assert state["stopCalls"] == 0
    assert state["isListening"] is True
    assert state["sourceListening"] is True
    return state


@pytest.mark.macos
def test_assembler_replaces_overlapping_ranges_and_corrects_final(harness: Harness) -> None:
    reply = harness.send(
        "assemble",
        events=[
            _event("started"),
            _event("partial", text="hello", start=0.0, end=0.4),
            _event("partial", text="hello world", start=0.0, end=0.8),
            _event("final", text="hello world", start=0.0, end=0.8),
            _event("final", text="hello there", start=0.0, end=0.8),
            _event("partial", text="friend", start=1.0, end=1.5),
            _event("final", text="hello there friend", start=0.2, end=1.5),
        ],
    )
    assert reply["initial"] == {"settled": "", "guess": "", "text": "", "isEmpty": True}
    snapshots = reply["snapshots"]
    assert [s["text"] for s in snapshots] == [
        "",
        "hello",
        "hello world",
        "hello world",
        "hello there",
        "hello there friend",
        "hello there friend",
    ]
    assert snapshots[1]["guess"] == "hello"
    assert snapshots[2]["settled"] == "" and snapshots[2]["guess"] == "hello world"
    assert snapshots[3]["settled"] == "hello world" and snapshots[3]["guess"] == ""
    assert snapshots[4]["settled"] == "hello there" and snapshots[4]["guess"] == ""
    assert snapshots[5]["settled"] == "hello there "
    assert snapshots[5]["guess"] == "friend"
    # The last final overlaps and replaces the corrected final and the partial.
    assert snapshots[6]["settled"] == "hello there friend"
    assert snapshots[6]["guess"] == ""
    assert reply["transcript"] == snapshots[6]


@pytest.mark.macos
def test_assembler_orders_ranges_ignores_non_words_and_clears_on_started(
    harness: Harness,
) -> None:
    reply = harness.send(
        "assemble",
        events=[
            _event("started"),
            _event("partial", text="second", start=2.0, end=3.0),
            _event("partial", text="first", start=0.0, end=1.0),
            _event("started"),
            _event("final", text="one", start=0.0, end=1.0),
            _event("final", text="two", start=2.0, end=3.0),
            _event("partial", text="guess", start=4.0, end=5.0),
            _event("level", value=0.5),
            _event("ended", reason="silence"),
            _event("started"),
        ],
    )
    snapshots = reply["snapshots"]
    assert snapshots[1]["guess"] == "second"
    assert snapshots[2]["guess"] == "first second"
    assert snapshots[3]["isEmpty"] is True
    assert snapshots[4]["settled"] == "one" and snapshots[4]["text"] == "one"
    assert snapshots[5]["settled"] == "one two"
    assert snapshots[6] == {
        "settled": "one two ",
        "guess": "guess",
        "text": "one two guess",
        "isEmpty": False,
    }
    assert snapshots[7] == snapshots[6], "level does not change words"
    assert snapshots[8] == snapshots[6], "ended does not change words"
    assert snapshots[9]["isEmpty"] is True
    assert reply["transcript"] == snapshots[9]


@pytest.mark.macos
@pytest.mark.parametrize("reason", END_REASONS)
def test_stop_for_each_reason_calls_fake_stop_once_and_remaps_reason(
    harness: Harness, reason: str
) -> None:
    added = harness.send("addListener", name="fan")
    assert uuid.UUID(added["uuid"])
    started = _started(harness)
    assert started["listeners"]["fan"] == [_event("started")]
    assert started["onEvents"] == [_event("started")]

    stopped = harness.send("stop", reason=reason)["state"]
    assert stopped["stopCalls"] == 1, "an active stop must physically stop the source"
    assert stopped["sourceListening"] is False
    assert stopped["isListening"] is False
    expected = [_event("started"), _event("ended", reason=reason)]
    assert stopped["listeners"]["fan"] == expected
    assert stopped["onEvents"] == expected

    # Fake stop() reports ended(.stopped); the explicit reason was remapped once and
    # a stop while inactive must not physically stop or report again.
    again = harness.send("stop", reason="failed")["state"]
    assert again["stopCalls"] == 1
    assert again["listeners"]["fan"] == expected
    assert again["onEvents"] == expected
    assert again["isListening"] is False


@pytest.mark.macos
def test_check_silence_stops_at_120_second_threshold(harness: Harness) -> None:
    harness.send("addListener", name="fan")
    _started(harness)
    harness.send("setClock", at=119.99)
    before = harness.send("checkSilence")["state"]
    assert before["stopCalls"] == 0
    assert before["isListening"] is True
    assert before["listeners"]["fan"] == [_event("started")]

    harness.send("setClock", at=120.0)
    after = harness.send("checkSilence")["state"]
    assert after["stopCalls"] == 1
    assert after["sourceListening"] is False
    assert after["isListening"] is False
    expected = [_event("started"), _event("ended", reason="silence")]
    assert after["listeners"]["fan"] == expected
    assert after["onEvents"] == expected


@pytest.mark.macos
def test_check_silence_measures_from_last_speech_activity(harness: Harness) -> None:
    harness.send("addListener", name="fan")
    _started(harness)
    harness.send("setClock", at=60.0)
    spoke = harness.send(
        "sourceEmit",
        event=_event("partial", text="still talking", start=0.0, end=1.0),
    )["state"]
    assert spoke["transcript"]["text"] == "still talking"

    harness.send("setClock", at=179.99)
    before = harness.send("checkSilence")["state"]
    assert before["stopCalls"] == 0
    assert before["isListening"] is True

    harness.send("setClock", at=180.0)
    after = harness.send("checkSilence")["state"]
    assert after["stopCalls"] == 1
    assert after["isListening"] is False
    assert after["listeners"]["fan"][-1] == _event("ended", reason="silence")


@pytest.mark.macos
@pytest.mark.parametrize("reason", END_REASONS)
def test_incoming_source_ended_updates_flags_without_physical_stop(
    harness: Harness, reason: str
) -> None:
    harness.send("addListener", name="fan")
    _started(harness)
    ended = harness.send("sourceEmit", event=_event("ended", reason=reason))["state"]
    assert ended["stopCalls"] == 0, "a source-reported end is not an explicit stop"
    assert ended["sourceListening"] is False
    assert ended["isListening"] is False
    assert ended["permissionDenied"] is (reason == "denied")
    assert ended["status"] == END_STATUS[reason]
    expected = [_event("started"), _event("ended", reason=reason)]
    assert ended["listeners"]["fan"] == expected
    assert ended["onEvents"] == expected

    after = harness.send("stop", reason="locked")["state"]
    assert after["stopCalls"] == 0
    assert after["isListening"] is False
    assert after["listeners"]["fan"] == expected
    assert after["onEvents"] == expected


@pytest.mark.macos
def test_begin_next_transcript_starts_a_fresh_panel_line_after_speech_finishes(
    harness: Harness,
) -> None:
    harness.send("addListener", name="fan")
    _started(harness)
    harness.send(
        "sourceEmit", event=_event("partial", text="write three startup ideas", start=0.0, end=1.0)
    )
    done = harness.send(
        "sourceEmit", event=_event("final", text="write three startup ideas", start=0.0, end=1.2)
    )["state"]
    assert done["transcript"]["text"] == "write three startup ideas"

    harness.send("beginNextTranscript", after=1.2)
    late = harness.send(
        "sourceEmit",
        event=_event("partial", text="write three startup ideas and", start=0.4, end=1.1),
    )["state"]
    assert late["transcript"]["text"] == "write three startup ideas and", (
        "a late revision before the boundary stays on the old line"
    )

    fresh = harness.send(
        "sourceEmit", event=_event("partial", text="draw a cat", start=1.25, end=1.8)
    )["state"]
    assert fresh["transcript"]["text"] == "draw a cat"
    assert fresh["isListening"] is True
    assert fresh["sourceListening"] is True
    assert fresh["listeners"]["fan"][-1] == _event(
        "partial", text="draw a cat", start=1.25, end=1.8
    )


@pytest.mark.macos
def test_event_fan_out_add_remove_ids_and_on_event(harness: Harness) -> None:
    first = harness.send("addListener", name="first")
    second = harness.send("addListener", name="second")
    first_id = uuid.UUID(first["uuid"])
    second_id = uuid.UUID(second["uuid"])
    assert first_id != second_id
    assert set(first["state"]["listenerIDs"]) == {"first"}
    assert uuid.UUID(first["state"]["listenerIDs"]["first"]) == first_id
    assert set(second["state"]["listenerIDs"]) == {"first", "second"}
    assert uuid.UUID(second["state"]["listenerIDs"]["first"]) == first_id
    assert uuid.UUID(second["state"]["listenerIDs"]["second"]) == second_id

    started = _started(harness)
    assert started["listeners"]["first"] == [_event("started")]
    assert started["listeners"]["second"] == [_event("started")]
    assert started["onEvents"] == [_event("started")]

    partial = harness.send("sourceEmit", event=_event("partial", text="hello", start=0.0, end=0.5))[
        "state"
    ]
    assert partial["transcript"] == {
        "settled": "",
        "guess": "hello",
        "text": "hello",
        "isEmpty": False,
    }
    final = harness.send(
        "sourceEmit", event=_event("final", text="hello world", start=0.0, end=0.8)
    )["state"]
    assert final["transcript"]["text"] == "hello world"
    expected_both = [
        _event("started"),
        _event("partial", text="hello", start=0.0, end=0.5),
        _event("final", text="hello world", start=0.0, end=0.8),
    ]
    assert final["listeners"]["first"] == expected_both
    assert final["listeners"]["second"] == expected_both
    assert final["onEvents"] == expected_both

    removed = harness.send("removeListener", name="first")["state"]
    assert set(removed["listenerIDs"]) == {"second"}
    assert uuid.UUID(removed["listenerIDs"]["second"]) == second_id
    after_remove = harness.send("sourceEmit", event=_event("level", value=0.25))["state"]
    level_event = _event("level", value=0.25)
    assert after_remove["listeners"]["first"] == expected_both
    assert after_remove["listeners"]["second"] == [*expected_both, level_event]
    assert after_remove["onEvents"] == [*expected_both, level_event]

    harness.send("removeRandomListener")
    removed_second = harness.send("removeListener", name="second")["state"]
    assert removed_second["listenerIDs"] == {}
    after_all = harness.send("sourceEmit", event=_event("level", value=0.75))["state"]
    assert after_all["listeners"]["second"] == after_remove["listeners"]["second"]
    assert after_all["onEvents"][-1] == _event("level", value=0.75)
    assert len(after_all["onEvents"]) == len(expected_both) + 2
