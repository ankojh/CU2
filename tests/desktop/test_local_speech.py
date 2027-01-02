"""Local speech model input: utterance cutting, previews, finals, stopping and fallback.

Compiles ``LocalSpeechInput.swift`` with a fake microphone and a fake model. No
microphone, no model download, no Speech framework recognition, no window.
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
HARNESS = REPO_ROOT / "tests" / "fixtures" / "local_speech_harness.swift"


@pytest.fixture(scope="session")
def harness_binary() -> Path:
    swiftc = require_swiftc()
    return cached_swift_harness(
        swiftc,
        [
            "-parse-as-library",
            "-Onone",
            *(
                str(MAC / name)
                for name in (
                    "SpeechEvents.swift",
                    "SpeechActivityGate.swift",
                    "SpeechInput.swift",
                    "LocalSpeechInput.swift",
                    "LiveRequest.swift",
                    "CommandEnvelope.swift",
                    "CloudPlanner.swift",
                    "CloudSpendLedger.swift",
                    "CloudSpeech.swift",
                    "CloudSpeechAdapters.swift",
                    "CloudSpeechSource.swift",
                )
            ),
            str(HARNESS),
        ],
        timeout=180,
    )


def _run(binary: Path, scenario: str) -> dict[str, Any]:
    done = subprocess.run([str(binary), scenario], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    result: dict[str, Any] = json.loads(done.stdout)
    return result


def _track(binary: Path, *levels: tuple[float, float]) -> list[dict[str, Any]]:
    """Feed (level, seconds) stretches of sound; return the reads that fell due."""
    reads: list[dict[str, Any]] = _run(
        binary, "track:" + ",".join(f"{level}x{seconds}" for level, seconds in levels)
    )["reads"]
    return reads


@pytest.mark.macos
def test_previews_while_speaking_then_one_final_at_the_pause(harness_binary: Path) -> None:
    reads = _track(harness_binary, (0, 1), (0.1, 1), (0, 0.6))
    assert [r["final"] for r in reads][-1] is True
    assert [r["final"] for r in reads].count(True) == 1
    assert len(reads) >= 3, "text shows up while the owner is still speaking"
    final = reads[-1]
    assert final["start"] == pytest.approx(0.7, abs=0.06), "a little sound before the first word"
    assert final["end"] == pytest.approx(2.0, abs=0.06)
    assert final["at"] == pytest.approx(2.35, abs=0.06)


@pytest.mark.macos
def test_a_short_pause_rereads_the_whole_sentence_as_the_same_phrase(harness_binary: Path) -> None:
    reads = _track(harness_binary, (0, 0.5), (0.1, 0.6), (0, 0.7), (0.1, 0.6), (0, 0.5))
    finals = [r for r in reads if r["final"]]
    assert len(finals) == 2
    assert finals[0]["start"] == finals[1]["start"]
    assert finals[1]["audio"] > 2.0, "the second read has the first words too"


@pytest.mark.macos
def test_a_long_pause_starts_a_new_phrase(harness_binary: Path) -> None:
    reads = _track(harness_binary, (0, 0.5), (0.1, 0.6), (0, 1.5), (0.1, 0.6), (0, 0.5))
    finals = [r for r in reads if r["final"]]
    assert len(finals) == 2
    assert finals[1]["start"] >= finals[0]["end"]
    assert finals[1]["audio"] < 1.6


@pytest.mark.macos
def test_speech_already_under_way_when_the_microphone_comes_on(harness_binary: Path) -> None:
    reads = _track(harness_binary, (0.1, 0.6), (0, 0.6))
    assert reads[-1]["final"] is True
    assert reads[-1]["start"] == 0


@pytest.mark.macos
def test_noise_clicks_and_quiet_voices(harness_binary: Path) -> None:
    assert _track(harness_binary, (0, 5)) == []
    assert _track(harness_binary, (0.002, 5)) == [], "steady room noise"
    assert _track(harness_binary, (0, 1), (0.5, 0.05), (0, 2)) == [], "a click"
    assert _track(harness_binary, (0.0005, 1), (0.006, 0.6), (0.0005, 0.6)), "a quiet voice"
    after_bang = _track(harness_binary, (0, 1), (0.6, 0.05), (0, 0.2), (0.02, 0.6), (0, 0.6))
    assert after_bang[-1]["final"] is True, "a bang must not hide the words after it"


@pytest.mark.macos
def test_endless_speech_is_cut_and_goes_on(harness_binary: Path) -> None:
    speech = [(0.1, 0.5), (0.0, 0.1)] * 110
    reads = _track(harness_binary, *speech)
    finals = [r for r in reads if r["final"]]
    assert len(finals) == 1
    assert finals[0]["audio"] == pytest.approx(60, abs=0.5)
    assert reads[-1]["start"] >= finals[0]["end"] - 0.6


@pytest.mark.macos
def test_fillers_are_dropped_and_real_words_kept(harness_binary: Path) -> None:
    spoken = {
        "Um, open Notes.": "Open Notes.",
        "So um the uh husband said yes, um": "So the husband said yes",
        "Uh.": "",
        "Uh-huh, open the album in the UM folder.": "Uh-huh, open the album in the UM folder.",
        "Open Slack and message Priya.": "Open Slack and message Priya.",
    }
    done = subprocess.run(
        [str(harness_binary), "fillers", *spoken], capture_output=True, text=True, timeout=20
    )
    assert json.loads(done.stdout)["texts"] == list(spoken.values())


def _texts(result: dict[str, Any], kind: str) -> list[str]:
    return [e["text"] for e in result["events"] if e["type"] == kind]


@pytest.mark.macos
def test_an_utterance_through_the_source(harness_binary: Path) -> None:
    result = _run(harness_binary, "utterance")
    assert result["events"][0] == {"type": "started"}
    assert _texts(result, "partial")[:2] == ["open", "open notes"]
    assert _texts(result, "final") == ["Open Notes."]
    assert result["events"][-1] == {"type": "ended", "reason": "stopped"}
    assert result["fallbackStarts"] == 0
    assert result["micStops"] >= 1 and result["listening"] is False


@pytest.mark.macos
def test_words_right_after_stop_are_a_new_request(harness_binary: Path) -> None:
    result = _run(harness_binary, "stop_word")
    finals = [e for e in result["events"] if e["type"] == "final"]
    assert [e["text"] for e in finals] == ["Stop.", "Open Notes."]
    assert finals[1]["start"] >= finals[0]["end"]


@pytest.mark.macos
def test_switching_off_right_after_speaking_keeps_the_last_words(harness_binary: Path) -> None:
    result = _run(harness_binary, "stop_early")
    assert _texts(result, "partial") == ["open"]
    assert result["events"][-1] == {"type": "ended", "reason": "stopped"}


@pytest.mark.macos
def test_a_slow_model_loses_no_utterance(harness_binary: Path) -> None:
    result = _run(harness_binary, "slow_model")
    starts = {e["start"] for e in result["events"] if e["type"] == "final"}
    assert len(starts) == 2


@pytest.mark.macos
def test_apple_speech_is_used_until_the_model_is_ready(harness_binary: Path) -> None:
    result = _run(harness_binary, "fallback")
    assert result["fallbackStarts"] == 1
    assert result["micStarts"] == 0
    assert _texts(result, "final") == ["from apple"]
    assert result["events"][-1] == {"type": "ended", "reason": "stopped"}


@pytest.mark.macos
@pytest.mark.parametrize(
    ("scenario", "reason"), [("locked", "locked"), ("denied", "denied"), ("model_fails", "failed")]
)
def test_ends_with_a_reason_and_the_microphone_off(
    harness_binary: Path, scenario: str, reason: str
) -> None:
    result = _run(harness_binary, scenario)
    assert result["events"][-1] == {"type": "ended", "reason": reason}
    assert result["listening"] is False
    assert result["micStarts"] == (0 if scenario == "locked" else 1)


@pytest.mark.macos
def test_a_new_input_device_keeps_listening_but_a_flapping_one_stops(harness_binary: Path) -> None:
    result = _run(harness_binary, "device_change")
    assert result["startsAfterOne"] == 2
    assert result["events"][-1] == {"type": "ended", "reason": "deviceLost"}
