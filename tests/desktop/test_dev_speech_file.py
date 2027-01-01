"""Dev-only --speak-file route: compile guard, fake file source and control file.

These tests compile ``DevSpeechFile.swift`` with ``-D DESKAGENT_DEV_HARNESS``
against stubs in ``tests/fixtures/dev_speech_file_harness.swift``. They never
start a microphone, request speech permission or run a real recognizer.
"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from tests.swift_cache import cached_swift_harness, require_swiftc

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "dev_speech_file_harness.swift"

pytestmark = pytest.mark.macos


def _float32_wav(path: Path, samples: list[float], rate: int) -> None:
    data = struct.pack(f"<{len(samples)}f", *samples)
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(data))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<IHHIIHH", 16, 3, 1, rate, rate * 4, 4, 32)
        + b"data"
        + struct.pack("<I", len(data))
        + data
    )
    path.write_bytes(header + data)


def _voiced_wav(path: Path) -> Path:
    samples = [0.0] * 1000
    samples[20] = 0.007  # below 0.008 threshold
    for index in range(100, 150):
        samples[index] = 0.02
    for index in range(400, 450):
        samples[index] = -0.03
    samples[800] = -0.02
    _float32_wav(path, samples, 1000)
    return path


def _silent_wav(path: Path) -> Path:
    _float32_wav(path, [0.0] * 500, 1000)
    return path


class Harness:
    def __init__(self, binary: Path, args: list[str] | None = None) -> None:
        self.process = subprocess.Popen(
            [str(binary), *(args or [])],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )

    def send(self, cmd: str, require_ok: bool = True, **fields: Any) -> dict[str, Any]:
        assert self.process.stdin is not None and self.process.stdout is not None
        self.process.stdin.write(json.dumps({"cmd": cmd, **fields}) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            _, error = self.process.communicate(timeout=5)
            raise AssertionError(f"dev speech harness exited early: {error}")
        reply: dict[str, Any] = json.loads(line)
        if require_ok:
            assert reply.get("ok") is True, reply
        return reply

    def state(self) -> dict[str, Any]:
        return self.send("state")

    def wait_for(self, predicate: Any, timeout: float = 2.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        state = self.state()
        while not predicate(state):
            if time.monotonic() >= deadline:
                raise AssertionError(f"timed out waiting for state: {state}")
            time.sleep(0.02)
            state = self.state()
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
def dev_harness_binary() -> Path:
    swiftc = require_swiftc()
    return cached_swift_harness(
        swiftc,
        [
            "-parse-as-library",
            "-Onone",
            "-D",
            "DESKAGENT_DEV_HARNESS",
            str(MAC / "SpeechEvents.swift"),
            str(MAC / "ActionGate.swift"),
            str(MAC / "DevSpeechFile.swift"),
            str(HARNESS),
        ],
        timeout=120,
    )


@pytest.fixture
def harness_factory(dev_harness_binary: Path) -> Any:
    created: list[Harness] = []

    def make(args: list[str] | None = None) -> Harness:
        instance = Harness(dev_harness_binary, args)
        created.append(instance)
        return instance

    yield make
    for instance in created:
        instance.close()


def _dev_only_line_numbers(text: str) -> set[int]:
    frames: list[list[bool]] = []  # [parent_is_dev, branch_is_dev]
    result: set[int] = set()
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#if"):
            parent = frames[-1][1] if frames else False
            is_dev = "DESKAGENT_DEV_HARNESS" in stripped and "!" not in stripped
            frames.append([parent, parent or is_dev])
        elif stripped.startswith("#elseif"):
            if frames:
                parent = frames[-1][0]
                is_dev = "DESKAGENT_DEV_HARNESS" in stripped and "!" not in stripped
                frames[-1][1] = parent or is_dev
        elif stripped.startswith("#else"):
            if frames:
                frames[-1][1] = frames[-1][0]
        elif stripped.startswith("#endif"):
            if frames:
                frames.pop()
        elif frames and frames[-1][1]:
            result.add(number)
    return result


def test_dev_speech_file_compile_guard_and_source_gating(tmp_path: Path) -> None:
    source = (MAC / "DevSpeechFile.swift").read_text(encoding="utf-8")
    non_empty = [line.strip() for line in source.splitlines() if line.strip()]
    assert non_empty[0] == "#if DESKAGENT_DEV_HARNESS"
    assert non_empty[-1] == "#endif"
    assert sum(line.startswith("#if") for line in non_empty) == 1
    assert sum(line.startswith("#endif") for line in non_empty) == 1

    flag_files = [
        path.name
        for path in sorted(MAC.glob("*.swift"))
        if "--speak-file" in path.read_text(encoding="utf-8")
    ]
    assert flag_files == ["DevSpeechFile.swift"]

    app = (MAC / "App.swift").read_text(encoding="utf-8")
    dev_lines = _dev_only_line_numbers(app)
    dev_refs = [
        number
        for number, line in enumerate(app.splitlines(), 1)
        if "DevSpeechFile" in line or "devSpeechFile" in line
    ]
    assert dev_refs, "App.swift must route the dev speech source"
    for number in dev_refs:
        assert number in dev_lines, f"App.swift line {number} uses DevSpeechFile outside dev guard"
    assert "private lazy var promptBar = PromptBar(agent: promptAgent)" in app

    speech_input = (MAC / "SpeechInput.swift").read_text(encoding="utf-8")
    input_dev_lines = _dev_only_line_numbers(speech_input)
    clock_refs = [
        number for number, line in enumerate(speech_input.splitlines(), 1) if "onFileClock" in line
    ]
    assert clock_refs
    for number in clock_refs:
        assert number in input_dev_lines, (
            f"SpeechInput.swift line {number} uses onFileClock outside dev guard"
        )

    prompt_agent = (MAC / "PromptAgent.swift").read_text(encoding="utf-8")
    agent_dev_lines = _dev_only_line_numbers(prompt_agent)
    diagnostic_refs = [
        number
        for number, line in enumerate(prompt_agent.splitlines(), 1)
        if "onDevToolEvent" in line
    ]
    assert diagnostic_refs
    for number in diagnostic_refs:
        assert number in agent_dev_lines, (
            f"PromptAgent.swift line {number} uses onDevToolEvent outside dev guard"
        )

    swiftc = shutil.which("swiftc")
    assert swiftc is not None
    probe = tmp_path / "probe.swift"
    probe.write_text(
        "import Foundation\nfunc probe() { _ = DevSpeechFile.self }\n", encoding="utf-8"
    )
    built = subprocess.run(
        [swiftc, "-typecheck", str(MAC / "DevSpeechFile.swift"), str(probe)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert built.returncode != 0, "non-dev compilation must not contain DevSpeechFile"
    assert "cannot find 'DevSpeechFile' in scope" in built.stderr


def test_dev_speech_wrapper_never_starts_microphone(dev_harness_binary: Path) -> None:
    source = (MAC / "DevSpeechFile.swift").read_text(encoding="utf-8")
    assert ".start()" not in source
    assert "AVAudioEngine(" not in source
    assert "source.transcribe(file: file" in source


def test_bounds_and_audio_event_measure_first_and_last_voiced_samples(
    harness_factory: Any, tmp_path: Path
) -> None:
    audio = _voiced_wav(tmp_path / "voiced.wav")
    harness = harness_factory()
    bounds = harness.send("bounds", audio=str(audio))
    assert bounds["first"] == pytest.approx(0.1, abs=1e-6)
    assert bounds["last"] == pytest.approx(0.801, abs=1e-6)
    assert bounds["duration"] == pytest.approx(1.0, abs=1e-6)

    events_path = tmp_path / "events.jsonl"
    harness.send("start", audio=str(audio), events=str(events_path), feedClock=1000.0)
    state = harness.wait_for(lambda s: "ended:stopped" in s["forwarded"], timeout=2.0)
    assert state["sourceListening"] is False
    assert state["stub"]["micStarts"] == 0
    assert state["stub"]["transcribeCalls"] == 1
    assert state["stub"]["lastPath"] == str(audio)
    assert state["stub"]["lastLocale"] == "en-US"
    assert state["forwarded"] == [
        "started",
        "partial:hel:0.0:0.5",
        "final:hello world:0.0:1.0",
        "ended:stopped",
    ]
    rows = state["events"]
    audio_rows = [row for row in rows if row.get("event") == "audio"]
    assert len(audio_rows) == 1
    row = audio_rows[0]
    assert row["id"] == "initial"
    assert "path" not in row and row["clock"] == "system_uptime"
    assert row["feed_start"] == pytest.approx(1000.0, abs=1e-6)
    assert row["speech_start"] == pytest.approx(1000.1, abs=1e-6)
    assert row["speech_end"] == pytest.approx(1000.801, abs=1e-6)
    assert row["duration"] == pytest.approx(1.0, abs=1e-6)
    transcripts = [row for row in rows if row.get("event") == "transcript"]
    assert [row["chars"] for row in transcripts] == [3, 11]
    assert all("text" not in row for row in transcripts)
    assert any(row.get("event") == "ended" and row["reason"] == "stopped" for row in rows)


def test_speak_file_requested_flag_and_invalid_input_never_falls_back_to_mic(
    harness_factory: Any, tmp_path: Path
) -> None:
    audio = _voiced_wav(tmp_path / "voiced.wav")

    plain = harness_factory()
    assert plain.send("requested")["requested"] is False

    events_path = tmp_path / "requested-events.jsonl"
    dev = harness_factory(["--speak-file", str(audio), "--speech-events", str(events_path)])
    assert dev.send("requested")["requested"] is True
    dev.send("startRequested", events=str(events_path))
    state = dev.wait_for(lambda s: "ended:stopped" in s["forwarded"], timeout=2.0)
    assert state["stub"]["micStarts"] == 0
    assert state["stub"]["transcribeCalls"] == 1
    assert state["stub"]["lastPath"] == str(audio)
    assert any(row.get("event") == "audio" for row in state["events"])

    missing_value = harness_factory(["--speak-file"])
    assert missing_value.send("requested")["requested"] is True
    missing_value.send("startRequested", events=str(tmp_path / "missing-events.jsonl"))
    failed = missing_value.wait_for(lambda s: "ended:failed" in s["forwarded"], timeout=2.0)
    assert failed["stub"]["micStarts"] == 0
    assert failed["stub"]["transcribeCalls"] == 0
    assert failed["sourceListening"] is False

    silent = _silent_wav(tmp_path / "silent.wav")
    silent_harness = harness_factory()
    silent_events = tmp_path / "silent-events.jsonl"
    assert silent_harness.send("bounds", require_ok=False, audio=str(silent))["ok"] is False
    silent_harness.send("start", audio=str(silent), events=str(silent_events))
    silent_state = silent_harness.wait_for(lambda s: "ended:failed" in s["forwarded"], timeout=2.0)
    assert silent_state["stub"]["micStarts"] == 0
    assert silent_state["stub"]["transcribeCalls"] == 0
    assert silent_state["sourceListening"] is False
    assert any(row.get("event") == "failed" for row in silent_state["events"])

    bad_path = harness_factory()
    bad_events = tmp_path / "bad-path-events.jsonl"
    bad_path.send("start", audio="/", events=str(bad_events))
    bad_state = bad_path.wait_for(lambda s: "ended:failed" in s["forwarded"], timeout=2.0)
    assert bad_state["stub"]["micStarts"] == 0
    assert bad_state["stub"]["transcribeCalls"] == 0


def test_results_script_pairs_actions_with_the_same_run_file_and_local_id(
    tmp_path: Path,
) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "event": "audio",
                        "id": "01",
                        "at": 1000.0,
                        "feed_start": 1000.0,
                        "speech_start": 1000.1,
                        "speech_end": 1000.2,
                        "duration": 1.0,
                    }
                ),
                json.dumps({"event": "ready", "id": "initial", "at": 1000.5}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    runs = tmp_path / "runs"
    runs.mkdir()
    failed_run = runs / "a.jsonl"
    failed_run.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "event": "action_start",
                        "id": "local-1",
                        "tool": "type_text",
                        "at": 1000.3,
                    }
                ),
                json.dumps(
                    {
                        "event": "action_end",
                        "id": "local-1",
                        "tool": "type_text",
                        "ok": False,
                        "at": 1000.35,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    ok_run = runs / "b.jsonl"
    ok_run.write_text(
        "\n".join(
            [
                json.dumps(
                    {"event": "action_start", "id": "local-1", "tool": "click", "at": 1000.4}
                ),
                json.dumps(
                    {
                        "event": "action_end",
                        "id": "local-1",
                        "tool": "click",
                        "ok": True,
                        "at": 1000.45,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    done = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "live_request_results.py"),
            str(events),
            str(runs),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    request = json.loads(done.stdout)["requests"][0]
    assert request["first_action"]["run_file"] == str(failed_run)
    assert request["first_successful"]["run_file"] == str(ok_run)
    assert request["first_successful"]["tool"] == "click"
    assert request["first_successful_latency"] == pytest.approx(0.3, abs=1e-6)
    assert request["next_useful"]["run_file"] == str(ok_run)
    assert request["latency"] is None


def test_results_script_requires_independent_matching_change(tmp_path: Path) -> None:
    events = tmp_path / "events.jsonl"
    runs = tmp_path / "runs"
    runs.mkdir()
    scope = dict(run="r", generation=2, clock="system_uptime")
    action = dict(id="a", tool="click")
    receipt = dict(event="fixture_change", at=10.2, id="a", reason="expected_change")

    def write(path: Path, *rows: dict[str, Any]) -> None:
        path.write_text("\n".join(json.dumps(scope | row) for row in reversed(rows)))

    def report() -> dict[str, Any]:
        script = REPO_ROOT / "scripts" / "live_request_results.py"
        data = subprocess.check_output([sys.executable, script, events, runs], text=True, timeout=5)
        assert "SECRET" not in data
        result: dict[str, Any] = json.loads(data)
        assert result["missing"] == int(result["median"] is None)
        assert result["median"] == result["requests"][0]["latency"]
        row: dict[str, Any] = result["requests"][0]
        return row

    start = dict(event="run_start", at=10, input="typed")
    launch = dict(id="a", tool="launch_app")
    write(
        events,
        start,
        dict(event="command_ready", id="b", at=10.005),
        dict(launch, event="action_start", at=10.02, exact_command_at=10.01),
        dict(launch, event="action_end", ok=True, at=10.04),
        dict(event="target_frontmost", id="a", at=10.2),
    )
    owner = dict(event="input", owner_or_unknown=True, source_pid=0)
    with events.open("a") as log:
        log.write("\n" + json.dumps(dict(owner, at=9)))
    row = report()
    assert row["latency"] == pytest.approx(0.2)
    assert (row["first_command_at"], row["command_at"]) == (10.005, 10.01)
    with events.open("a") as log:
        log.write("\n" + json.dumps(dict(owner, at=10.17)))
    assert report()["reason"] == "owner_input"

    audio = dict(event="audio", id="clip", at=9, feed_start=9, speech_start=9.1, speech_end=10)
    accepted = dict(event="speech_accepted", at=10.001)
    link = dict(accepted, id="clip")
    write(
        runs / "r.jsonl",
        dict(start, input="speech", at=9.5),
        accepted,
        dict(event="engine_ready", at=9.6),
        dict(event="scene_ready", at=9.7),
        dict(action, event="action_start", id="early", at=9.8, gate_at=9.75),
        dict(event="command_ready", id="b", at=10.005),
        dict(event="command_ready", id="a", at=10.01),
        dict(action, event="action_start", at=10.02, gate_at=10.015, arguments="SECRET"),
        dict(action, event="action_end", at=10.1, ok=True),
        dict(action, event="action_start", at=10.05, id="b"),
        dict(action, event="action_end", at=10.15, id="b", ok=True),
        dict(event="result", at=10.3, ok=True),
    )
    early = dict(receipt, id="early", at=9.9)
    write(events, audio, link, early)
    row = report()
    assert row["early"] and row["first_visible_action"] == 9.9 and row["latency"] is None
    write(events, audio, link, early, receipt)
    row = report()
    assert row["first_visible_action"] == 9.9 and row["verified_at"] == 10.2
    assert row["first_action"]["id"] == "early" and row["verified_step"] == "a"
    assert row["latency"] == pytest.approx(0.2)
    assert row["from_speech_start"] == pytest.approx(1.1)
    assert row["action_time"] == pytest.approx(0.13)
    assert (row["engine_ready_at"], row["scene_ready_at"]) == (9.6, 9.7)
    write(events, audio, link, receipt, dict(event="input", at=10.17, owner_or_unknown=True))
    assert report()["reason"] == "owner_input"
    assert [row[k + "_at"] for k in ("command", "gate", "dispatch", "ack", "completion")] == [
        10.01,
        10.015,
        10.02,
        10.1,
        10.3,
    ]
    for change in (
        dict(event="input"),
        dict(event="window_changed"),
        dict(run="x"),
        dict(generation=3),
        dict(id="x"),
        dict(at=10.01),
        dict(at=10.4),
        dict(clock="wall"),
        dict(reason="SECRET"),
    ):
        write(events, audio, link, receipt | change)
        row = report()
        assert row["latency"] is None and row["first_visible_action"] is None, change
    with (runs / "r.jsonl").open("a") as log:
        log.write("\n" + json.dumps(dict(scope, event="interrupt", at=10.16)))
    write(events, audio, link, receipt)
    assert report()["reason"] == "interrupted"


def _standard_world() -> dict[str, Any]:
    return {
        "windows": [
            {"window": 101, "pid": 100, "ownerName": "Google Chrome"},
            {"window": 150, "pid": 100, "ownerName": "Google Chrome"},
            {"window": 8210, "pid": 9937, "ownerName": "Google Chrome"},
            {"window": 202, "pid": 200, "ownerName": "Notes"},
            {"window": 5001, "pid": 2193, "ownerName": "WhatsApp"},
            {"window": 5002, "pid": 2194, "ownerName": "Messages"},
            {"window": 5003, "pid": 2195, "ownerName": "Mail"},
            {"window": 7443, "pid": 2196, "ownerName": "TextEdit"},
        ],
        "identities": {
            "100": {"name": "Google Chrome", "bundleID": "com.google.Chrome"},
            "9937": {"name": "Google Chrome", "bundleID": "com.google.Chrome"},
            "200": {"name": "Notes", "bundleID": "com.apple.Notes"},
            "2193": {"name": "WhatsApp", "bundleID": "net.whatsapp.WhatsApp"},
            "2194": {"name": "Messages", "bundleID": "com.apple.MobileSMS"},
            "2195": {"name": "Mail", "bundleID": "com.apple.mail"},
            "2196": {"name": "TextEdit", "bundleID": "com.apple.TextEdit"},
            "2197": {"name": "Calculator", "bundleID": "com.apple.calculator"},
        },
        "appBundles": {
            "Google Chrome": "com.google.Chrome",
            "Notes": "com.apple.Notes",
            "WhatsApp": "net.whatsapp.WhatsApp",
            "Messages": "com.apple.MobileSMS",
            "Mail": "com.apple.mail",
            "TextEdit": "com.apple.TextEdit",
            "Calculator": "com.apple.calculator",
        },
        "bundleNames": {
            "com.google.Chrome": "Google Chrome",
            "com.apple.Notes": "Notes",
            "net.whatsapp.WhatsApp": "WhatsApp",
            "com.apple.MobileSMS": "Messages",
            "com.apple.mail": "Mail",
            "com.apple.TextEdit": "TextEdit",
            "com.apple.calculator": "Calculator",
        },
    }


def test_owned_windows_gate_allows_new_windows_of_owned_apps(
    harness_factory: Any, tmp_path: Path
) -> None:
    harness = harness_factory(["--speech-owned-windows", "101"])
    baseline = [
        {"window": 101, "pid": 100, "ownerName": "Google Chrome"},
        {"window": 150, "pid": 100, "ownerName": "Google Chrome"},
        {"window": 202, "pid": 200, "ownerName": "Notes"},
    ]
    harness.send(
        "setWorld",
        windows=baseline,
        identities={
            "100": {"name": "Google Chrome", "bundleID": "com.google.Chrome"},
            "200": {"name": "Notes", "bundleID": "com.apple.Notes"},
            "300": {"name": "Safari", "bundleID": "com.apple.Safari"},
        },
    )
    installed = harness.send(
        "install",
        audio=str(tmp_path / "initial.wav"),
        control=str(tmp_path / "owned-control.json"),
        events=str(tmp_path / "owned-events.jsonl"),
    )
    assert installed["agent"]["gateCount"] == 3
    harness.send(
        "setWorld",
        windows=[
            *baseline,
            {"window": 301, "pid": 100, "ownerName": "Google Chrome"},
            {"window": 302, "pid": 100, "ownerName": "Google Chrome"},
            {"window": 401, "pid": 300, "ownerName": "Safari"},
        ],
    )
    cases = [
        ("click", {"name": "Save", "window_id": 150}, "deny"),
        ("click", {"name": "Save", "window_id": 101}, "allow"),
        ("click", {"name": "Save", "window_id": 301}, "allow"),
        ("click", {"name": "Save", "window_id": 401}, "deny"),
        ("get_window_state", {"window_id": 150}, "deny"),
        ("get_window_state", {"window_id": 301}, "allow"),
        ("get_window_state", {"window_id": 401}, "deny"),
        (
            "run_steps",
            {
                "steps": [
                    {"tool": "click", "args": {"window_id": 301, "name": "OK"}},
                    {"tool": "type_text", "args": {"window_id": 302, "text": "hi"}},
                ]
            },
            "allow",
        ),
        (
            "run_steps",
            {
                "steps": [
                    {"tool": "click", "args": {"window_id": 301, "name": "OK"}},
                    {"tool": "type_text", "args": {"window_id": 401, "text": "hi"}},
                ]
            },
            "deny",
        ),
    ]
    for tool, arguments, expected in cases:
        decision = harness.send("gateCheck", index=1, tool=tool, arguments=arguments)["decision"]
        assert decision["kind"] == expected, (tool, arguments, decision)
        if expected == "deny":
            assert "[101]" in decision.get("reason", ""), (tool, arguments, decision)


def _event_time(events: list[dict[str, Any]], name: str) -> float:
    matches = [event["at"] for event in events if event.get("name") == name]
    assert matches, f"missing {name} event in {events}"
    return float(matches[-1])


def test_control_file_validation_repeats_and_delays_voice_start(
    harness_factory: Any, tmp_path: Path
) -> None:
    control = tmp_path / "control.json"
    events_path = tmp_path / "control-events.jsonl"
    harness = harness_factory()
    installed = harness.send(
        "install",
        audio=str(tmp_path / "initial.wav"),
        control=str(control),
        events=str(events_path),
    )
    assert installed["voice"]["startCount"] == 0
    assert installed["agent"]["newConversationCount"] == 1
    assert installed["agent"]["prepareCount"] == 1
    ready = [row for row in installed["events"] if row.get("event") == "ready"]
    assert len(ready) == 1
    assert ready[0]["events"] == str(events_path)
    assert ready[0]["pid"] == harness.process.pid
    assert isinstance(ready[0]["ax_self_trusted"], bool)
    assert "bundle_id" in ready[0] and "executable" in ready[0]
    assert installed["agent"]["events"][0]["name"] == "newConversation"
    assert installed["agent"]["devToolHooked"] is True
    diagnostic = harness.send(
        "devEvent", row={"event": "correction_interrupt", "tool": "type_text"}
    )
    diag_rows = [row for row in diagnostic["events"] if row.get("event") == "correction_interrupt"]
    assert len(diag_rows) == 1
    assert diag_rows[0]["id"] == "initial" and diag_rows[0]["tool"] == "type_text"

    started = harness.wait_for(lambda s: s["voice"]["startCount"] >= 1, timeout=2.0)
    delay = _event_time(started["voice"]["events"], "startListening") - _event_time(
        started["agent"]["events"], "prepare"
    )
    assert 0.9 <= delay <= 1.6, f"initial start delay was {delay}"

    def counters(state: dict[str, Any]) -> tuple[int, int, int, int]:
        return (
            state["agent"]["newConversationCount"],
            state["agent"]["stopCount"],
            state["voice"]["stopCount"],
            state["voice"]["startCount"],
        )

    baseline = counters(started)
    assert baseline == (1, 0, 0, 1)
    invalid_controls = [
        "not json",
        json.dumps({"id": "02"}),
        json.dumps({"id": "02", "audio": "relative/a.wav"}),
        json.dumps({"id": "initial", "audio": "/tmp/a.wav"}),
        json.dumps({"id": 2, "audio": "/tmp/a.wav"}),
    ]
    for payload in invalid_controls:
        control.write_text(payload, encoding="utf-8")
        time.sleep(0.35)
        state = harness.state()
        assert counters(state) == baseline, payload
        assert not [row for row in state["events"] if row.get("event") == "reset"], payload

    audio_two = tmp_path / "two.wav"
    control.write_text(json.dumps({"id": "02", "audio": str(audio_two)}), encoding="utf-8")
    reset_two = harness.wait_for(lambda s: s["agent"]["newConversationCount"] >= 2, timeout=1.5)
    assert reset_two["agent"]["stopCount"] == 1
    assert reset_two["voice"]["stopCount"] == 1
    assert reset_two["voice"]["startCount"] == 1, "voice must wait after reset"
    assert any(row.get("event") == "reset" and row.get("id") == "02" for row in reset_two["events"])
    started_two = harness.wait_for(lambda s: s["voice"]["startCount"] >= 2, timeout=2.0)
    delay_two = _event_time(started_two["voice"]["events"], "startListening") - _event_time(
        started_two["agent"]["events"], "prepare"
    )
    assert 0.9 <= delay_two <= 1.6, f"second start delay was {delay_two}"

    audio_three = tmp_path / "three.wav"
    control.write_text(json.dumps({"id": "03", "audio": str(audio_three)}), encoding="utf-8")
    reset_three = harness.wait_for(lambda s: s["agent"]["newConversationCount"] >= 3, timeout=1.5)
    assert reset_three["agent"]["stopCount"] == 2
    assert reset_three["voice"]["stopCount"] == 2
    assert reset_three["voice"]["startCount"] == 2, "voice must wait after second reset"
    started_three = harness.wait_for(lambda s: s["voice"]["startCount"] >= 3, timeout=2.0)
    delay_three = _event_time(started_three["voice"]["events"], "startListening") - _event_time(
        started_three["agent"]["events"], "prepare"
    )
    assert 0.9 <= delay_three <= 1.6, f"third start delay was {delay_three}"
    assert counters(started_three) == (3, 2, 2, 3)
    assert started_three["agent"]["prepareCount"] == 3
    resets = [row for row in started_three["events"] if row.get("event") == "reset"]
    assert [row["id"] for row in resets] == ["02", "03"]
    assert all(row["at"] > 0 for row in resets)

    control.write_text(json.dumps({"id": "04", "stop": True}), encoding="utf-8")
    stopped = harness.wait_for(lambda s: s["agent"]["stopCount"] >= 3, timeout=1.5)
    assert stopped["agent"]["newConversationCount"] == 3
    assert stopped["voice"]["stopCount"] == 3
    assert stopped["voice"]["startCount"] == 3, "stop must not schedule another start"
    stopped_rows = [row for row in stopped["events"] if row.get("event") == "stopped"]
    assert [row["id"] for row in stopped_rows] == ["04"]


def test_owned_windows_gate_limits_writes_to_declared_windows(
    harness_factory: Any, tmp_path: Path
) -> None:
    control = tmp_path / "owned-control.json"
    events_path = tmp_path / "owned-events.jsonl"
    harness = harness_factory(["--speech-owned-windows", "101,202"])
    harness.send("setWorld", **_standard_world())
    installed = harness.send(
        "install",
        audio=str(tmp_path / "initial.wav"),
        control=str(control),
        events=str(events_path),
    )
    assert installed["agent"]["gateCount"] == 3, "owned-window gate is inserted after SpeakingGate"
    owned_rows = [row for row in installed["events"] if row.get("event") == "owned_windows"]
    assert len(owned_rows) == 1
    assert sorted(owned_rows[0]["allowed"]) == [101, 202]
    assert "com.google.chrome" in owned_rows[0]["allowed_apps"]
    assert "com.apple.notes" in owned_rows[0]["allowed_apps"]

    cases = [
        ("get_window_state", {}, "deny"),
        ("get_window_state", {"window_id": 101}, "allow"),
        ("mcp__cua__list_windows", {}, "allow"),
        ("list_apps", {}, "allow"),
        ("launch_app", {"name": "Notes"}, "allow"),
        ("launch_app", {"name": "WhatsApp"}, "deny"),
        ("bring_to_front", {"pid": 200}, "allow"),
        ("bring_to_front", {"pid": 100}, "deny"),
        ("bring_to_front", {"pid": 100, "window_id": 101}, "allow"),
        ("bring_to_front", {"pid": 1}, "deny"),
        ("click", {"name": "Save"}, "deny"),
        ("click", {"name": "Save", "window_id": 999}, "deny"),
        ("click", {"name": "Save", "window_id": 101}, "allow"),
        ("mcp__cua__type_text", {"pid": 200, "window_id": 202, "text": "hi"}, "allow"),
        ("run_script", {"window_id": 101}, "deny"),
        (
            "run_steps",
            {"window_id": 101, "steps": [{"tool": "click", "args": {"name": "Ok"}}]},
            "allow",
        ),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [{"tool": "click", "args": {"name": "Ok", "window_id": 999}}],
            },
            "deny",
        ),
        (
            "run_steps",
            {"window_id": 101, "steps": [{"click": {"window_id": 303}}]},
            "deny",
        ),
        (
            "run_steps",
            {"window_id": 101, "steps": [{"tool": "click", "args": {"window_id": 202}}]},
            "allow",
        ),
        (
            "run_steps",
            {"steps": [{"tool": "click", "args": {"window_id": 101, "name": "OK"}}]},
            "allow",
        ),
        ("run_steps", {"steps": [{"click": {"window_id": 202}}]}, "allow"),
        (
            "run_steps",
            {
                "steps": [
                    {"tool": "click", "args": {"window_id": 101}},
                    {"tool": "type_text", "args": {"window_id": 999, "text": "x"}},
                ]
            },
            "deny",
        ),
        (
            "run_steps",
            {"steps": [{"click": {"window_id": 101}}, {"type_text": {"window_id": 303}}]},
            "deny",
        ),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [
                    {"wait_for": 0.1},
                    {"tool": "type_text", "args": {"text": "hi"}},
                ],
            },
            "allow",
        ),
    ]
    for tool, arguments, expected in cases:
        decision = harness.send("gateCheck", index=1, tool=tool, arguments=arguments)["decision"]
        assert decision["kind"] == expected, (tool, arguments, decision)
        if expected == "deny":
            assert "[101, 202]" in decision.get("reason", ""), (tool, arguments, decision)


def test_owned_windows_gate_restricts_launch_urls_and_names_allowed_windows(
    harness_factory: Any, tmp_path: Path
) -> None:
    harness = harness_factory(["--speech-owned-windows", "202,101"])
    harness.send("setWorld", **_standard_world())
    harness.send(
        "install",
        audio=str(tmp_path / "initial.wav"),
        control=str(tmp_path / "url-control.json"),
        events=str(tmp_path / "url-events.jsonl"),
    )
    local_file = tmp_path / "fixture.html"
    local_file.write_text("<h1>local</h1>", encoding="utf-8")

    cases = [
        ("launch_app", {"bundle_id": "com.google.Chrome"}, "allow"),
        ("launch_app", {"bundle_id": "com.google.Chrome", "urls": []}, "allow"),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": ["http://127.0.0.1:50775/"]},
            "allow",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": ["http://localhost:8000/watch/x"]},
            "allow",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": ["http://[::1]:8000/"]},
            "allow",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": [local_file.as_uri()]},
            "allow",
        ),
        (
            "launch_app",
            {
                "bundle_id": "com.google.Chrome",
                "urls": ["https://www.youtube.com/results?search_query=sourdough"],
            },
            "deny",
        ),
        (
            "launch_app",
            {
                "bundle_id": "com.google.Chrome",
                "urls": ["http://127.0.0.1:8000/", "https://youtube.com"],
            },
            "deny",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "url": "https://example.com"},
            "deny",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": "http://127.0.0.1:8000/"},
            "deny",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": ["http://127.0.0.1.evil.com/"]},
            "deny",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": ["http://localhost@evil.com/"]},
            "deny",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": ["chrome://settings"]},
            "deny",
        ),
        (
            "launch_app",
            {"bundle_id": "com.google.Chrome", "urls": ["file:///etc/passwd"]},
            "deny",
        ),
        (
            "launch_app",
            {
                "bundle_id": "com.google.Chrome",
                "additional_arguments": ["--new-window", "https://youtube.com"],
            },
            "deny",
        ),
        ("browser_prepare", {"pid": 9937, "window_id": 8210}, "deny"),
        (
            "browser_navigate",
            {"pid": 9937, "window_id": 8210, "url": "https://youtube.com"},
            "deny",
        ),
        ("hotkey", {"pid": 9937, "window_id": 8210, "keys": ["cmd", "t"]}, "deny"),
        ("hotkey", {"pid": 9937, "window_id": 8210, "keys": ["cmd", "l"]}, "deny"),
        ("hotkey", {"pid": 100, "window_id": 101, "keys": ["cmd", "t"]}, "allow"),
        ("open", {"url": "https://youtube.com"}, "deny"),
        ("run_script", {"window_id": 101, "script": "open https://youtube.com"}, "deny"),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [
                    {
                        "tool": "launch_app",
                        "args": {
                            "bundle_id": "com.google.Chrome",
                            "urls": ["https://www.youtube.com/"],
                        },
                    }
                ],
            },
            "deny",
        ),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [
                    {
                        "tool": "launch_app",
                        "args": {
                            "bundle_id": "com.google.Chrome",
                            "urls": ["http://127.0.0.1:8000/"],
                        },
                    }
                ],
            },
            "allow",
        ),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [
                    {
                        "tool": "launch_app",
                        "args": {"urls": ["http://127.0.0.1:8000/"]},
                    }
                ],
            },
            "deny",
        ),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [{"tool": "run_script", "args": {"script": "open x"}}],
            },
            "deny",
        ),
    ]
    for tool, arguments, expected in cases:
        decision = harness.send("gateCheck", index=1, tool=tool, arguments=arguments)["decision"]
        assert decision["kind"] == expected, (tool, arguments, decision)
        if expected == "deny":
            assert "[101, 202]" in decision.get("reason", ""), (tool, arguments, decision)


def test_owned_windows_gate_blocks_private_apps_foreign_reads_and_desktop_captures(
    harness_factory: Any, tmp_path: Path
) -> None:
    harness = harness_factory(["--speech-owned-windows", "101"])
    harness.send("setWorld", **_standard_world())
    harness.send(
        "install",
        audio=str(tmp_path / "initial.wav"),
        control=str(tmp_path / "privacy-control.json"),
        events=str(tmp_path / "privacy-events.jsonl"),
    )

    cases = [
        # WhatsApp, Messages, and Mail refused for launch, raise, and read.
        ("launch_app", {"name": "WhatsApp"}, "deny"),
        ("launch_app", {"bundle_id": "net.whatsapp.WhatsApp"}, "deny"),
        ("launch_app", {"pid": 2193}, "deny"),
        ("launch_app", {"path": "/Applications/WhatsApp.app"}, "deny"),
        ("launch_app", {"name": "Messages"}, "deny"),
        ("launch_app", {"bundle_id": "com.apple.MobileSMS"}, "deny"),
        ("launch_app", {"pid": 2194}, "deny"),
        ("launch_app", {"name": "Mail"}, "deny"),
        ("launch_app", {"bundle_id": "com.apple.mail"}, "deny"),
        ("launch_app", {"pid": 2195}, "deny"),
        ("launch_app", {"bundle_id": "com.google.Chrome", "name": "WhatsApp"}, "deny"),
        ("launch_app", {}, "deny"),
        ("bring_to_front", {"name": "WhatsApp"}, "deny"),
        ("bring_to_front", {"bundle_id": "net.whatsapp.WhatsApp"}, "deny"),
        ("bring_to_front", {"pid": 2193}, "deny"),
        ("bring_to_front", {"pid": 2193, "window_id": 5001}, "deny"),
        ("bring_to_front", {"name": "Messages"}, "deny"),
        ("bring_to_front", {"bundle_id": "com.apple.MobileSMS", "window_id": 5002}, "deny"),
        ("bring_to_front", {"pid": 2194}, "deny"),
        ("bring_to_front", {"name": "Mail"}, "deny"),
        ("bring_to_front", {"bundle_id": "com.apple.mail", "window_id": 5003}, "deny"),
        ("bring_to_front", {"pid": 2195}, "deny"),
        ("bring_to_front", {"name": "Google Chrome"}, "deny"),
        ("bring_to_front", {"pid": 9937, "window_id": 8210}, "deny"),
        ("bring_to_front", {"pid": 100}, "deny"),
        ("bring_to_front", {"pid": 100, "window_id": 101}, "allow"),
        ("get_window_state", {"pid": 2193, "window_id": 5001}, "deny"),
        ("get_browser_state", {"pid": 2193, "window_id": 5001}, "deny"),
        ("get_window_state", {"pid": 2194, "window_id": 5002}, "deny"),
        ("get_window_state", {"pid": 2195, "window_id": 5003}, "deny"),
        ("get_page_text", {"pid": 2195, "window_id": 5003}, "deny"),
        ("zoom", {"pid": 2193, "window_id": 5001}, "deny"),
        ("verify_state", {"pid": 2194, "window_id": 5002}, "deny"),
        # Owner's other Chrome windows refused for read (same PID and separate PID).
        ("get_window_state", {"pid": 100, "window_id": 150}, "deny"),
        ("get_window_state", {"pid": 9937, "window_id": 8210}, "deny"),
        ("get_browser_state", {"pid": 9937, "window_id": 8210}, "deny"),
        ("zoom", {"pid": 9937, "window_id": 8210}, "deny"),
        ("page", {"window_id": 8210}, "deny"),
        ("get_window_state", {"pid": 9937, "window_id": 101}, "deny"),
        ("get_window_state", {"window_id": 101, "include_screenshot": True}, "allow"),
        ("get_browser_state", {"pid": 100, "window_id": 101}, "allow"),
        ("zoom", {"pid": 100, "window_id": 101}, "allow"),
        ("verify_state", {"pid": 100, "window_id": 101}, "allow"),
        ("browser_dialog", {"action": "inspect", "window_id": 8210}, "deny"),
        ("browser_dialog", {"action": "inspect", "window_id": 101}, "allow"),
        # Whole-desktop captures refused even with an owned window_id.
        ("get_desktop_state", {}, "deny"),
        ("get_desktop_state", {"window_id": 101}, "deny"),
        ("screenshot", {}, "deny"),
        ("capture_screen", {"window_id": 101}, "deny"),
        ("take_screenshot", {}, "deny"),
        ("get_screenshot", {"window_id": 101}, "deny"),
        ("desktop_screenshot", {}, "deny"),
        ("get_accessibility_tree", {"window_id": 101}, "deny"),
        # list_windows / list_apps allowed without foreign filter.
        ("list_windows", {}, "allow"),
        ("list_apps", {}, "allow"),
        ("list_windows", {"pid": 100}, "allow"),
        ("list_windows", {"pid": 2193}, "deny"),
        ("list_windows", {"pid": 9937}, "deny"),
        ("list_windows", {"app": "WhatsApp"}, "deny"),
        # run_steps cannot sneak private launch/read/desktop capture.
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [{"tool": "get_window_state", "args": {"window_id": 8210}}],
            },
            "deny",
        ),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [{"tool": "get_desktop_state", "args": {}}],
            },
            "deny",
        ),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [{"tool": "launch_app", "args": {"name": "WhatsApp"}}],
            },
            "deny",
        ),
        (
            "run_steps",
            {
                "window_id": 101,
                "steps": [{"tool": "bring_to_front", "args": {"pid": 2194}}],
            },
            "deny",
        ),
    ]
    for tool, arguments, expected in cases:
        decision = harness.send("gateCheck", index=1, tool=tool, arguments=arguments)["decision"]
        assert decision["kind"] == expected, (tool, arguments, decision)
        if expected == "deny":
            assert "[101]" in decision.get("reason", ""), (tool, arguments, decision)


def test_owned_windows_gate_extra_allowed_apps_allows_new_windows_only(
    harness_factory: Any, tmp_path: Path
) -> None:
    harness = harness_factory(
        ["--speech-owned-windows", "101", "--speech-owned-apps", "TextEdit,com.apple.calculator"]
    )
    world = _standard_world()
    harness.send("setWorld", **world)
    installed = harness.send(
        "install",
        audio=str(tmp_path / "initial.wav"),
        control=str(tmp_path / "extra-control.json"),
        events=str(tmp_path / "extra-events.jsonl"),
    )
    owned_rows = [row for row in installed["events"] if row.get("event") == "owned_windows"]
    assert "com.apple.textedit" in owned_rows[0]["allowed_apps"]
    assert "com.apple.calculator" in owned_rows[0]["allowed_apps"]

    # Add newly created TextEdit and Calculator windows after install.
    harness.send(
        "setWorld",
        windows=[
            *world["windows"],
            {"window": 9001, "pid": 2196, "ownerName": "TextEdit"},
            {"window": 9002, "pid": 2197, "ownerName": "Calculator"},
        ],
    )
    cases = [
        ("launch_app", {"name": "TextEdit"}, "allow"),
        ("launch_app", {"bundle_id": "com.apple.TextEdit"}, "allow"),
        ("launch_app", {"name": "Calculator"}, "allow"),
        ("launch_app", {"bundle_id": "com.apple.calculator"}, "allow"),
        ("launch_app", {"name": "WhatsApp"}, "deny"),
        ("launch_app", {"name": "Messages"}, "deny"),
        ("launch_app", {"name": "Mail"}, "deny"),
        # Preexisting owner TextEdit window 7443 stays blocked.
        ("get_window_state", {"pid": 2196, "window_id": 7443}, "deny"),
        ("type_text", {"pid": 2196, "window_id": 7443, "text": "x"}, "deny"),
        ("bring_to_front", {"pid": 2196}, "deny"),
        ("bring_to_front", {"pid": 2196, "window_id": 7443}, "deny"),
        # Newly created TextEdit & Calculator windows allowed.
        ("get_window_state", {"pid": 2196, "window_id": 9001}, "allow"),
        ("type_text", {"pid": 2196, "window_id": 9001, "text": "hello"}, "allow"),
        ("bring_to_front", {"pid": 2196, "window_id": 9001}, "allow"),
        ("bring_to_front", {"pid": 2197}, "allow"),
        ("click", {"pid": 2197, "window_id": 9002, "name": "7"}, "allow"),
    ]
    for tool, arguments, expected in cases:
        decision = harness.send("gateCheck", index=1, tool=tool, arguments=arguments)["decision"]
        assert decision["kind"] == expected, (tool, arguments, decision)
        if expected == "deny":
            assert "[101]" in decision.get("reason", ""), (tool, arguments, decision)
