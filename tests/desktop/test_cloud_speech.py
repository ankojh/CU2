"""Ticket CU-19: interruptible cloud speech without local inference.

Linux-runnable tests cover static isolation (no ``import Speech``), Xcode
project registration, header-only auth, Info.plist/docs accuracy, pricing
alignment, fixture metadata, and the offline replay comparison report.

macOS tests compile ``CloudSpeech*.swift`` with ``tests/fixtures/cloud_speech_harness.swift``
(no ``Speech`` framework linked) against fake socket, fake mic, and fake clock.
"""

from __future__ import annotations

import json
import plistlib
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from bench.cloud_speech_compare import (
    CORPUS_PATH,
    DISCLAIMER,
    compare,
    format_table,
    provider_messages,
)
from bench.pricing import (
    GEMINI_LIVE_MODEL,
    OPENAI_REALTIME_TRANSCRIBE_MODEL,
    SPEECH_PRICING_DATE,
    compute_speech_cost_micro_usd,
    speech_worst_case_reservation_micro_usd,
)
from tests.swift_cache import cached_swift_harness, require_swiftc

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "cloud_speech_harness.swift"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "cloud_speech"

CLOUD_SWIFT_FILES = (
    "CloudSpeech.swift",
    "CloudSpeechAdapters.swift",
    "CloudSpeechSource.swift",
)


# --------------------------------------------------------------------------
# Linux-runnable static, fixture, pricing, and replay comparison checks
# --------------------------------------------------------------------------


def test_cloud_speech_files_do_not_import_apple_speech() -> None:
    for name in CLOUD_SWIFT_FILES:
        text = (MAC / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*import\s+Speech\b", text, re.MULTILINE), (
            f"{name} must never import Apple's Speech framework"
        )
        for forbidden in ("SpeechTranscriber", "SpeechAnalyzer", "SFSpeechRecognizer"):
            assert forbidden not in text, f"{name} must not reference {forbidden}"

    for pure_name in ("CloudSpeech.swift", "CloudSpeechAdapters.swift"):
        text = (MAC / pure_name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*import\s+AVFoundation\b", text, re.MULTILINE)
        assert not re.search(r"^\s*import\s+AppKit\b", text, re.MULTILINE)


def test_cloud_speech_files_registered_in_xcode_project() -> None:
    pbx = (MAC.parent / "DeskAgent.xcodeproj" / "project.pbxproj").read_text(encoding="utf-8")
    for name in CLOUD_SWIFT_FILES:
        assert f"/* {name} in Sources */" in pbx, f"{name} missing from PBXBuildFile/Sources"
        assert f"path = {name};" in pbx, f"{name} missing from PBXFileReference"


def test_cloud_speech_header_only_auth_and_pinned_hosts() -> None:
    adapters = (MAC / "CloudSpeechAdapters.swift").read_text(encoding="utf-8")
    assert '"Authorization"' in adapters
    assert '"Bearer \\(trimmed)"' in adapters
    assert '"x-goog-api-key"' in adapters
    assert "?key=" not in adapters
    assert "access_token=" not in adapters
    assert "url.query == nil" in adapters

    core = (MAC / "CloudSpeech.swift").read_text(encoding="utf-8")
    assert "wss://api.openai.com/v1/realtime?intent=transcription" in core
    assert "wss://generativelanguage.googleapis.com/ws/" in core
    assert "?key=" not in core

    source = (MAC / "CloudSpeechSource.swift").read_text(encoding="utf-8")
    assert "URLSessionConfiguration.ephemeral" in source
    assert "completionHandler(nil)" in source  # no redirects
    assert 'url.query == "intent=transcription"' in source


def test_info_plist_and_docs_reflect_on_device_and_cloud_modes() -> None:
    plist = plistlib.loads((MAC / "Info.plist").read_bytes())
    mic_desc = plist["NSMicrophoneUsageDescription"]
    assert "On-Device" in mic_desc and "Cloud" in mic_desc and "consent" in mic_desc
    speech_desc = plist["NSSpeechRecognitionUsageDescription"]
    assert "On-Device" in speech_desc and "not used in Cloud or Typed Only" in speech_desc

    privacy = (REPO_ROOT / "docs" / "privacy.md").read_text(encoding="utf-8")
    assert "On-Device (default)" in privacy
    assert "Cloud (opt-in, off by default)" in privacy
    assert "Typed Only" in privacy
    assert "deskagent.openai.realtime.api_key.v1" in privacy
    assert "deskagent.gemini.live.api_key.v1" in privacy

    macos_doc = (REPO_ROOT / "docs" / "macos.md").read_text(encoding="utf-8")
    assert "Audio in On-Device mode (default) does not leave the Mac" in macos_doc
    assert "Audio in Cloud mode (opt-in, off by default) leaves the Mac" in macos_doc
    assert "Typed Only mode" in macos_doc


def test_swift_cloud_speech_pricing_constants_match_python() -> None:
    swift = (MAC / "CloudSpeech.swift").read_text(encoding="utf-8")
    assert f'static let pricingDate = "{SPEECH_PRICING_DATE}"' in swift
    assert f'static let openAIModel = "{OPENAI_REALTIME_TRANSCRIBE_MODEL}"' in swift
    assert f'static let geminiModel = "{GEMINI_LIVE_MODEL}"' in swift
    assert 'Decimal(string: "0.017"' in swift
    assert 'Decimal(string: "2.50"' in swift
    assert 'Decimal(string: "15.00"' in swift
    assert "static let geminiAudioTokensPerSecond = 25" in swift


def test_fixtures_record_source_url_and_date() -> None:
    for name in ("openai_realtime_events.json", "gemini_live_events.json"):
        data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        assert data["source_url"].startswith("https://")
        assert data["pricing_url"].startswith("https://")
        assert data["doc_date"] == SPEECH_PRICING_DATE
        assert data["events"]
        assert "tool_call_event" in data
    corpus = json.loads((FIXTURES / "replay_corpus.json").read_text(encoding="utf-8"))
    assert corpus["source"] == "simulation"
    assert corpus["doc_date"] == SPEECH_PRICING_DATE
    ids = {row["id"] for row in corpus["scenarios"]}
    assert {
        "pause_in_sentence",
        "correction",
        "restart_after_stop",
        "overlapping_sound_no_words",
        "late_final_after_stop",
        "repeated_stop",
        "provider_loss_mid_utterance",
        "duplicate_and_out_of_order",
    } <= ids


def test_offline_replay_comparison_report_is_simulation_only() -> None:
    report = compare()
    assert report["status"] == "SIMULATION_ONLY"
    assert report["is_live_measurement"] is False
    assert report["disclaimer"] == DISCLAIMER
    for provider in ("openai", "gemini"):
        row = report["providers"][provider]
        assert row["correction_errors"] == 0
        assert row["wrong_acceptances"] == 0
        assert row["real_delay_ms"] is None
        assert row["real_accuracy"] is None
        assert row["real_cost_micro_usd"] is None
        assert row["reservation_1min_micro_usd"] == speech_worst_case_reservation_micro_usd(
            provider, duration_seconds=60
        )
        assert row["simulated_median_endpoint_delay_ms"] is not None

    table = format_table(report)
    assert DISCLAIMER in table
    assert "missing" in table

    proc = subprocess.run(
        [sys.executable, "-m", "bench.cloud_speech_compare", "--json"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    parsed = json.loads(proc.stdout)
    assert parsed["status"] == "SIMULATION_ONLY"
    assert parsed["is_live_measurement"] is False


# --------------------------------------------------------------------------
# macOS Swift harness tests (zero Speech framework linked)
# --------------------------------------------------------------------------


@pytest.fixture(scope="session")
def cloud_harness_binary() -> Path:
    swiftc = require_swiftc()
    return cached_swift_harness(
        swiftc,
        [
            "-parse-as-library",
            "-Onone",
            str(MAC / "SpeechEvents.swift"),
            str(MAC / "SpeechActivityGate.swift"),
            str(MAC / "LiveRequest.swift"),
            str(MAC / "CommandEnvelope.swift"),
            str(MAC / "CloudPlanner.swift"),
            str(MAC / "CloudSpendLedger.swift"),
            str(MAC / "CloudSpeech.swift"),
            str(MAC / "CloudSpeechAdapters.swift"),
            str(MAC / "CloudSpeechSource.swift"),
            str(HARNESS),
        ],
        timeout=180,
    )


def _send(binary: Path, cmd: str, **fields: Any) -> dict[str, Any]:
    done = subprocess.run(
        [str(binary)],
        input=json.dumps({"cmd": cmd, **fields}) + "\n",
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert done.returncode == 0, done.stderr
    reply: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    assert reply.get("ok") is True, reply
    return reply


@pytest.mark.macos
def test_adapters_parse_fixtures_unknown_malformed_and_error(cloud_harness_binary: Path) -> None:
    for provider, fname in (
        ("openai", "openai_realtime_events.json"),
        ("gemini", "gemini_live_events.json"),
    ):
        fx = json.loads((FIXTURES / fname).read_text(encoding="utf-8"))
        messages = [json.dumps(e) for e in fx["events"]]
        messages.append("{not valid json")
        messages.append(json.dumps(fx["tool_call_event"]))
        res = _send(cloud_harness_binary, "parseFixture", provider=provider, messages=messages)
        kinds = [e["type"] for e in res["events"]]
        assert "sessionReady" in kinds
        assert "partial" in kinds
        assert "final" in kinds
        assert "error" in kinds
        assert any(e.get("code") == "malformed_json" for e in res["events"] if e["type"] == "error")
        assert any(
            e.get("code") == "unexpected_tool_call" for e in res["events"] if e["type"] == "error"
        )
        # Ensure error messages never carry the simulated raw error body.
        assert "Simulated error body" not in json.dumps(res["events"])
        if provider == "gemini":
            assert res["droppedOutputCount"] >= 2


@pytest.mark.macos
def test_connect_requests_keep_key_in_header_only(cloud_harness_binary: Path) -> None:
    canary = "sk-canary-SECRET-9999"
    oai = _send(cloud_harness_binary, "connectRequest", provider="openai", apiKey=canary)
    assert oai["valid"] is True
    assert oai["scheme"] == "wss"
    assert oai["host"] == "api.openai.com"
    assert oai["query"] == "intent=transcription"
    assert oai["headerKeys"] == ["Authorization"]
    assert oai["urlContainsKey"] is False

    gem = _send(cloud_harness_binary, "connectRequest", provider="gemini", apiKey=canary)
    assert gem["valid"] is True
    assert gem["scheme"] == "wss"
    assert gem["host"] == "generativelanguage.googleapis.com"
    assert gem["query"] is None
    assert gem["headerKeys"] == ["x-goog-api-key"]
    assert gem["urlContainsKey"] is False


@pytest.mark.macos
def test_factory_never_creates_on_device_in_cloud_or_typed_only(cloud_harness_binary: Path) -> None:
    assert _send(cloud_harness_binary, "factoryCheck", mode="cloud")["onDeviceCalls"] == 0
    assert _send(cloud_harness_binary, "factoryCheck", mode="typed_only")["onDeviceCalls"] == 0
    assert _send(cloud_harness_binary, "factoryCheck", mode="on_device")["onDeviceCalls"] == 1


@pytest.mark.macos
def test_no_consent_or_no_key_opens_zero_sockets_and_zero_mics(cloud_harness_binary: Path) -> None:
    no_consent = _send(
        cloud_harness_binary,
        "runScenario",
        provider="openai",
        consented=False,
        apiKey="sk-test-canary",
        ops=[{"op": "start"}],
    )
    assert no_consent["socketCount"] == 0
    assert no_consent["micStartCalls"] == 0

    no_key = _send(
        cloud_harness_binary,
        "runScenario",
        provider="gemini",
        consented=True,
        apiKey="",
        ops=[{"op": "start"}],
    )
    assert no_key["socketCount"] == 0
    assert no_key["micStartCalls"] == 0


@pytest.mark.macos
def test_consent_belongs_to_one_provider_and_malformed_fails_closed(
    cloud_harness_binary: Path,
) -> None:
    res = _send(cloud_harness_binary, "consentCheck")
    assert res["initialMode"] == "on_device"
    assert res["initialOpenAI"] is False
    assert res["afterGrantOpenAI"] is True
    assert res["afterGrantGemini"] is False
    assert res["afterSwitchOpenAI"] is False
    assert res["afterSwitchGemini"] is False
    assert res["afterOffGemini"] is False
    assert res["malformedMode"] == "typed_only"


@pytest.mark.macos
def test_partials_prepare_only_in_cloud_mode_and_final_sends_once(
    cloud_harness_binary: Path,
) -> None:
    steps = [
        {"t": 1.0, "op": "started"},
        {"t": 1.1, "op": "partial", "text": "Open Notes", "start": 0.0, "end": 0.5},
        {"t": 1.3, "op": "partial", "text": "Open Notes and write hello", "start": 0.0, "end": 1.0},
        {"t": 1.5, "op": "final", "text": "Open Notes and write hello", "start": 0.0, "end": 1.2},
        {"t": 1.6, "op": "final", "text": "Open Notes and write hello", "start": 0.0, "end": 1.2},
        {"t": 3.0, "op": "tick"},
    ]
    cloud = _send(cloud_harness_binary, "livePartials", prepareOnly=True, steps=steps)
    partial_cmds = cloud["steps"][1] + cloud["steps"][2]
    assert not any(c["type"] in ("openApp", "send") for c in partial_cmds)
    assert any(c["type"] == "warm" for c in cloud["steps"][1])
    assert any(c["type"] == "inspectFront" for c in cloud["steps"][1])
    # A final alone does not start work: the owner may only have paused.
    assert not any(c["type"] == "send" for c in cloud["steps"][3])
    final_sends = [c for c in cloud["steps"][5] if c["type"] == "send"]
    assert len(final_sends) == 1
    assert final_sends[0]["text"] == "[finished speaking] Open Notes and write hello"
    # Duplicate final is ignored.
    assert cloud["steps"][4] == []

    # Same script with prepareOnly=False (on-device) keeps existing behaviour.
    on_device = _send(cloud_harness_binary, "livePartials", prepareOnly=False, steps=steps)
    assert any(c["type"] == "openApp" for c in on_device["steps"][2])

    # Partial "stop" still stops in cloud mode (removes effects).
    stop_res = _send(
        cloud_harness_binary,
        "livePartials",
        prepareOnly=True,
        steps=[
            {"t": 1.0, "op": "started"},
            {"t": 1.1, "op": "partial", "text": "stop", "start": 0.0, "end": 0.3},
            {"t": 1.5, "op": "tick"},
        ],
    )
    assert any(c["type"] == "stop" for c in stop_res["steps"][2])


@pytest.mark.macos
def test_provider_loss_overflow_spend_refusal_canary_and_tool_call(
    cloud_harness_binary: Path,
) -> None:
    canary = "sk-CANARY-DO-NOT-LEAK-777"

    # Provider loss mid-utterance: nothing accepted, mic stopped, no reconnect.
    loss = _send(
        cloud_harness_binary,
        "runScenario",
        provider="openai",
        apiKey=canary,
        ops=[
            {"op": "start"},
            {"op": "socketOpen"},
            {"op": "socketMessage", "json": json.dumps({"type": "session.updated"})},
            {
                "op": "socketMessage",
                "json": json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.delta",
                        "item_id": "i1",
                        "delta": "open Mail and",
                    }
                ),
            },
            {"op": "socketError", "code": f"err_{canary}"},
            {
                "op": "socketMessage",
                "json": json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": "i1",
                        "transcript": "open Mail and send",
                    }
                ),
            },
        ],
    )
    assert loss["state"] == "lost"
    assert loss["socketCount"] == 1
    assert loss["micStopCalls"] >= 1
    assert not any(e["type"] == "final" for e in loss["events"])
    assert canary not in json.dumps(loss["logs"])
    assert canary not in json.dumps(loss["statuses"])

    # Buffer overflow while connecting (OpenAI 24kHz * 2B * 2s = 96,000B).
    overflow = _send(
        cloud_harness_binary,
        "runScenario",
        provider="openai",
        apiKey=canary,
        ops=[
            {"op": "start"},
            {"op": "micPCM", "bytes": 60_000, "energy": 0.05},
            {"op": "micPCM", "bytes": 40_000, "energy": 0.001},
        ],
    )
    assert overflow["state"] == "lost"
    assert overflow["bufferedBytes"] == 0
    assert any(log.get("error_code") == "buffer_overflow" for log in overflow["logs"])

    # Spend refusal before first audio: 0 sockets, 0 mic starts.
    refused = _send(
        cloud_harness_binary,
        "runScenario",
        provider="openai",
        apiKey=canary,
        runCapMicroUSD=100,
        dailyCapMicroUSD=100,
        ops=[{"op": "start"}],
    )
    assert refused["socketCount"] == 0
    assert refused["micStartCalls"] == 0

    # Gemini tool call immediately terminates the session and nothing runs.
    tool = _send(
        cloud_harness_binary,
        "runScenario",
        provider="gemini",
        apiKey=canary,
        ops=[
            {"op": "start"},
            {"op": "socketOpen"},
            {"op": "socketMessage", "json": json.dumps({"setupComplete": {}})},
            {
                "op": "socketMessage",
                "json": json.dumps({"toolCall": {"functionCalls": [{"name": "shell"}]}}),
            },
        ],
    )
    assert tool["state"] == "lost"
    assert tool["micStopCalls"] >= 1
    assert not any(e["type"] == "final" for e in tool["events"])
    assert any(log.get("error_code") == "unexpected_tool_call" for log in tool["logs"])

    # Unknown usage charged at full reserved upper bound after audio leaves;
    # repeated Stop (3x) is harmless and stops mic exactly once.
    unknown = _send(
        cloud_harness_binary,
        "runScenario",
        provider="openai",
        apiKey=canary,
        ops=[
            {"op": "start"},
            {"op": "socketOpen"},
            {"op": "socketMessage", "json": json.dumps({"type": "session.updated"})},
            {"op": "micPCM", "bytes": 4_800, "energy": 0.05},
            {"op": "stop"},
            {"op": "stop"},
            {"op": "stop"},
        ],
    )
    expected_bound = speech_worst_case_reservation_micro_usd("openai", duration_seconds=60)
    assert unknown["ledger"]["run_actual_micro_usd"] == 0
    assert unknown["ledger"]["run_unknown_micro_usd"] == expected_bound
    assert unknown["ledger"]["run_committed_micro_usd"] == expected_bound
    assert unknown["micStopCalls"] == 1

    # Stop while connecting releases the unused reservation and ignores late finals.
    stop_connecting = _send(
        cloud_harness_binary,
        "runScenario",
        provider="openai",
        apiKey=canary,
        ops=[
            {"op": "start"},
            {"op": "stop"},
            {"op": "socketOpen"},
            {"op": "socketMessage", "json": json.dumps({"type": "session.updated"})},
            {
                "op": "socketMessage",
                "json": json.dumps(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": "late-1",
                        "transcript": "open Mail",
                    }
                ),
            },
        ],
    )
    assert stop_connecting["state"] == "stopped"
    assert stop_connecting["ledger"]["run_committed_micro_usd"] == 0
    assert not any(e["type"] in ("started", "final") for e in stop_connecting["events"])

    # Mid-stream spend refusal: slice 1 (60s OpenAI = 17,000 uUSD) fits under 20,000 uUSD,
    # slice 2 (>60s audio) is refused and stops mic + socket immediately.
    mid_refused = _send(
        cloud_harness_binary,
        "runScenario",
        provider="openai",
        apiKey=canary,
        runCapMicroUSD=20_000,
        dailyCapMicroUSD=20_000,
        ops=[
            {"op": "start"},
            {"op": "socketOpen"},
            {"op": "socketMessage", "json": json.dumps({"type": "session.updated"})},
            {"op": "micPCM", "bytes": 2_880_000, "energy": 0.05},  # 60.0s @ 24kHz PCM16
            {"op": "micPCM", "bytes": 4_800, "energy": 0.05},  # triggers slice 2
        ],
    )
    assert mid_refused["state"] == "stopped"
    assert mid_refused["micStopCalls"] >= 1
    assert any(log.get("error_code") == "run_spend_cap" for log in mid_refused["logs"])


OPENAI_DONE = "conversation.item.input_audio_transcription.completed"
OPENAI_DELTA = "conversation.item.input_audio_transcription.delta"


def _said(*wire: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"op": "socketMessage", "json": json.dumps(w)} for w in wire]


def _audio(seconds: float, energy: float) -> list[dict[str, Any]]:
    """OpenAI-rate microphone audio in 0.1 s steps, with the clock running."""
    step = [{"op": "micPCM", "bytes": 4_800, "energy": energy}, {"op": "advance", "seconds": 0.1}]
    return step * round(seconds * 10)


SESSION = [{"op": "start"}, {"op": "socketOpen"}, *_said({"type": "session.updated"})]
QUIET, VOICE = 0.001, 0.05


def _sends(result: dict[str, Any]) -> list[str]:
    return [c["text"] for c in result["commands"] if c["type"] == "send"]


def _commits(result: dict[str, Any]) -> int:
    return sum("input_audio_buffer.commit" in m for m in result["controlMessages"])


def _run(binary: Path, ops: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    return _send(binary, "runScenario", provider="openai", apiKey="sk-test", ops=ops, **fields)


@pytest.mark.macos
@pytest.mark.parametrize("provider", ["openai", "gemini"])
def test_replay_corpus_through_the_real_path(cloud_harness_binary: Path, provider: str) -> None:
    corpus = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    for scenario in corpus["scenarios"]:
        start = [{"op": "start"}, {"op": "socketOpen"}]
        ops: list[dict[str, Any]] = list(start)
        messages = provider_messages(provider, scenario["steps"])
        for step, wire in zip(scenario["steps"], messages, strict=True):
            ops += [{"op": "micPCM", "bytes": 3_200, "energy": QUIET}]
            ops += [{"op": "advance", "seconds": 0.1}]
            if step["op"] == "start":
                ops += start
            elif step["op"] == "stop":
                ops += [{"op": "stop"}]
            elif step["op"] == "loss":
                ops += [{"op": "socketError", "code": step["code"]}]
            elif step["op"] == "level":
                ops += [{"op": "micPCM", "bytes": 3_200, "energy": step["value"]}]
            elif step["op"] == "silence_timeout":
                ops += [{"op": "advance", "seconds": 31}, {"op": "checkTimeouts"}]
            elif wire is not None:
                ops += _said(wire)
        ops += [{"op": "advance", "seconds": 1.3}, {"op": "advance", "seconds": 1.3}]
        res = _send(
            cloud_harness_binary, "runScenario", provider=provider, apiKey="k-test", ops=ops
        )
        expected = scenario["expected_accepted"]
        want = [] if expected is None else [f"[finished speaking] {expected}"]
        assert _sends(res) == want, scenario["id"]
        assert not any(c["type"] == "openApp" for c in res["commands"]), scenario["id"]


@pytest.mark.macos
def test_each_utterance_is_committed_once_and_noise_ends_nothing(
    cloud_harness_binary: Path,
) -> None:
    spoken = [*SESSION, *_audio(0.5, QUIET), *_audio(0.5, VOICE), *_audio(0.8, QUIET)]
    done = _said({"type": OPENAI_DONE, "item_id": "a", "transcript": "open Notes"})
    res = _run(cloud_harness_binary, [*spoken, *done, *_audio(10, QUIET), {"op": "checkTimeouts"}])
    # Another commit would hold no speech, and OpenAI answers an empty one with an error.
    assert _commits(res) == 1
    assert res["state"] == "listening"
    assert _sends(res) == ["[finished speaking] open Notes"]

    # A cough: committed, never answered, and the session goes on.
    cough = _run(cloud_harness_binary, [*spoken, *_audio(6, QUIET), {"op": "checkTimeouts"}])
    assert _commits(cough) == 1
    assert cough["state"] == "listening"
    assert _sends(cough) == []

    # Words were shown but never confirmed: that is a loss, not a command.
    shown = _said({"type": OPENAI_DELTA, "item_id": "a", "delta": "open Notes"})
    lost = _run(cloud_harness_binary, [*spoken, *shown, *_audio(6, QUIET), {"op": "checkTimeouts"}])
    assert lost["state"] == "lost"
    assert _sends(lost) == []

    # Steady sound after the last word still ends the utterance.
    noisy = [*SESSION, *_audio(0.5, QUIET), *_audio(0.3, VOICE), *shown, *_audio(3.5, VOICE)]
    assert _commits(_run(cloud_harness_binary, noisy)) == 1


@pytest.mark.macos
def test_pause_keeps_one_request_and_mic_off_sends_no_partial(cloud_harness_binary: Path) -> None:
    talk = [*SESSION, *_audio(0.5, QUIET), *_audio(0.5, VOICE), *_audio(0.7, QUIET)]
    first = _said({"type": OPENAI_DONE, "item_id": "a", "transcript": "open Notes"})
    more = _said({"type": OPENAI_DELTA, "item_id": "b", "delta": "no, open"})
    second = _said({"type": OPENAI_DONE, "item_id": "b", "transcript": "no, open Mail"})
    paused = [*talk, *first, *_audio(0.4, VOICE), *more, *_audio(0.7, QUIET), *second]
    res = _run(cloud_harness_binary, [*paused, *_audio(1.5, QUIET)])
    assert _sends(res) == ["[finished speaking] open Notes no, open Mail"]

    # The second item is shown before the first is confirmed; both survive, in order.
    crossed = [*talk, *_said({"type": OPENAI_DELTA, "item_id": "a", "delta": "open"})]
    crossed += [*_audio(0.4, VOICE), *more, *_audio(0.1, VOICE), *first, *_audio(0.7, QUIET)]
    res = _run(cloud_harness_binary, [*crossed, *second, *_audio(1.5, QUIET)])
    assert _sends(res) == ["[finished speaking] open Notes no, open Mail"]

    off = _run(cloud_harness_binary, [*talk, *first, *_audio(0.2, VOICE), *more, {"op": "stop"}])
    assert _sends(off) == []
    assert any(c["type"] == "dropped" for c in off["commands"])


@pytest.mark.macos
def test_slow_connection_and_words_spoken_while_connecting(cloud_harness_binary: Path) -> None:
    ready = [{"op": "socketOpen"}, *_said({"type": "session.updated"})]
    slow = _run(cloud_harness_binary, [{"op": "start"}, *_audio(5, QUIET), *ready])
    assert slow["state"] == "listening", "silence while connecting loses nothing"

    early = [{"op": "start"}, *_audio(0.3, QUIET), *_audio(0.8, VOICE), *_audio(0.4, QUIET)]
    res = _run(cloud_harness_binary, [*early, *ready, *_audio(0.5, QUIET)])
    assert _commits(res) == 1


@pytest.mark.macos
def test_speech_cost_adds_up_and_limits_do_not_outlive_a_session(
    cloud_harness_binary: Path,
) -> None:
    def utterance(item: str) -> list[dict[str, Any]]:
        return [
            *_audio(0.5, QUIET),
            *_audio(0.5, VOICE),
            *_audio(0.7, QUIET),
            *_said(
                {
                    "type": OPENAI_DONE,
                    "item_id": item,
                    "transcript": "open Notes",
                    "usage": {"type": "duration", "seconds": 1.7},
                }
            ),
        ]

    res = _run(cloud_harness_binary, [*SESSION, *utterance("a"), *utterance("b"), {"op": "stop"}])
    both = compute_speech_cost_micro_usd("openai", audio_input_seconds=3.4)
    assert both is not None
    assert both <= res["ledger"]["run_actual_micro_usd"] <= both + 2
    assert res["ledger"]["run_unknown_micro_usd"] == 0

    # An open microphone leaves the planner's call slots free.
    assert _run(cloud_harness_binary, [*SESSION, *utterance("a")])["callsInFlight"] == 0

    # Ten sessions of unknown cost pass one run's cap, but not the day's.
    once = [*SESSION, *_audio(0.1, VOICE), {"op": "stop"}]
    many = _run(cloud_harness_binary, once * 10, ownRuns=True)
    assert many["socketCount"] == 10
    bound = speech_worst_case_reservation_micro_usd("openai", duration_seconds=60)
    assert bound is not None
    assert many["ledger"]["day_committed_micro_usd"] == 10 * bound


@pytest.mark.macos
def test_same_script_yields_same_internal_events_across_providers(
    cloud_harness_binary: Path,
) -> None:
    oai_msgs = [
        json.dumps({"type": "session.updated"}),
        json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.delta",
                "item_id": "u1",
                "delta": "open Notes",
            }
        ),
        json.dumps(
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "u1",
                "transcript": "open Notes, no, open Mail",
            }
        ),
    ]
    gem_msgs = [
        json.dumps({"setupComplete": {}}),
        json.dumps({"serverContent": {"interimInputTranscription": {"text": "open Notes"}}}),
        json.dumps(
            {"serverContent": {"inputTranscription": {"text": "open Notes, no, open Mail"}}}
        ),
    ]
    oai = _send(cloud_harness_binary, "parseFixture", provider="openai", messages=oai_msgs)
    gem = _send(cloud_harness_binary, "parseFixture", provider="gemini", messages=gem_msgs)
    oai_core = [
        (e["type"], e.get("text"))
        for e in oai["events"]
        if e["type"] in ("sessionReady", "partial", "final")
    ]
    gem_core = [
        (e["type"], e.get("text"))
        for e in gem["events"]
        if e["type"] in ("sessionReady", "partial", "final")
    ]
    assert (
        oai_core
        == gem_core
        == [
            ("sessionReady", None),
            ("partial", "open Notes"),
            ("final", "open Notes, no, open Mail"),
        ]
    )


@pytest.mark.macos
def test_swift_and_python_cloud_speech_pricing_agree(cloud_harness_binary: Path) -> None:
    vectors: list[dict[str, Any]] = [
        {"provider": "openai", "audio_input_seconds": 12.5, "duration_seconds": 60},
        {"provider": "openai", "audio_input_seconds": 60.0, "duration_seconds": 120},
        {
            "provider": "gemini",
            "input_audio_tokens": 1500,
            "input_text_tokens": 200,
            "output_audio_tokens": 0,
            "output_text_tokens": 1,
            "thinking_tokens": 0,
            "duration_seconds": 60,
        },
        {
            "provider": "gemini",
            "input_audio_tokens": 3000,
            "input_text_tokens": 50,
            "output_audio_tokens": 50,
            "output_text_tokens": 0,
            "thinking_tokens": 10,
            "duration_seconds": 60,
        },
    ]
    res = _send(cloud_harness_binary, "pricing", vectors=vectors)
    assert res["pricing_date"] == SPEECH_PRICING_DATE
    for vec, got in zip(vectors, res["results"], strict=True):
        want_cost = compute_speech_cost_micro_usd(
            vec["provider"],
            audio_input_seconds=vec.get("audio_input_seconds", 0.0),
            input_audio_tokens=vec.get("input_audio_tokens", 0),
            input_text_tokens=vec.get("input_text_tokens", 0),
            output_audio_tokens=vec.get("output_audio_tokens", 0),
            output_text_tokens=vec.get("output_text_tokens", 0),
            thinking_tokens=vec.get("thinking_tokens", 0),
        )
        want_resv = speech_worst_case_reservation_micro_usd(
            vec["provider"],
            duration_seconds=vec["duration_seconds"],
        )
        assert got["cost_micro_usd"] == want_cost
        assert got["reservation_micro_usd"] == want_resv
