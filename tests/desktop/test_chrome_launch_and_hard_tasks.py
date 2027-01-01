"""Tests for the video/chat hard benchmark tasks and launch_app window guidance."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import types
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from bench import prompt_hard

REPO_ROOT = Path(__file__).resolve().parents[2]
FRONT_WINDOW = REPO_ROOT / "mac" / "DeskAgent" / "FrontWindow.swift"
CLAUDE_SESSION = REPO_ROOT / "mac" / "DeskAgent" / "ClaudeSession.swift"
COMMAND_ENVELOPE = REPO_ROOT / "mac" / "DeskAgent" / "CommandEnvelope.swift"
ACTION_GATE = REPO_ROOT / "mac" / "DeskAgent" / "ActionGate.swift"


def _serve(mode: str) -> tuple[ThreadingHTTPServer, str, list[dict[str, Any]]]:
    received: list[dict[str, Any]] = []
    server = prompt_hard.make_server({"web": mode}, received)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    return server, base, received


def _post(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        reply: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
        return reply


def _fake_run(stdout: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(stdout=stdout)


@pytest.mark.allow_loopback
def test_hard_video_server_range_and_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    # The clip's contents do not matter here, so the test does not need ffmpeg.
    monkeypatch.setattr(prompt_hard, "_video_bytes", lambda _slug, _color: bytes(4096))
    server, base, received = _serve("video")
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            home = resp.read().decode("utf-8")
        assert "LocalTube Benchmark" in home
        assert "Urban Gardening Basics" in home
        assert "Sourdough Starter Guide" in home
        assert home.index("Urban Gardening Basics") < home.index("Sourdough Starter Guide")

        with urllib.request.urlopen(f"{base}/?q=sourdough", timeout=5) as resp:
            filtered = resp.read().decode("utf-8")
        assert "Sourdough Starter Guide" in filtered
        assert "Urban Gardening Basics" not in filtered

        with urllib.request.urlopen(f"{base}/watch/sourdough-starter", timeout=5) as resp:
            watch = resp.read().decode("utf-8")
        assert "<video" in watch and "/video/sourdough-starter.mp4" in watch

        req = urllib.request.Request(
            f"{base}/video/sourdough-starter.mp4", headers={"Range": "bytes=0-127"}
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 206
            assert resp.headers.get("Content-Type") == "video/mp4"
            assert resp.headers.get("Accept-Ranges") == "bytes"
            assert len(resp.read()) == 128

        # No telemetry yet -> fail
        assert not prompt_hard.check(
            {"web": "video"}, "video", "sourdough-starter", {"received": received}
        )

        # Single seek / insufficient wall-clock elapsed -> fail
        received.extend(
            [
                {
                    "kind": "video",
                    "slug": "sourdough-starter",
                    "currentTime": 0.0,
                    "paused": False,
                    "at": 100.0,
                },
                {
                    "kind": "video",
                    "slug": "sourdough-starter",
                    "currentTime": 5.0,
                    "paused": False,
                    "at": 100.1,
                },
            ]
        )
        assert not prompt_hard.check(
            {"web": "video"}, "video", "sourdough-starter", {"received": received}
        )

        # Real progressing playback -> pass
        received.clear()
        received.extend(
            [
                {
                    "kind": "video",
                    "slug": "sourdough-starter",
                    "currentTime": 0.2,
                    "paused": False,
                    "at": 100.0,
                },
                {
                    "kind": "video",
                    "slug": "sourdough-starter",
                    "currentTime": 1.1,
                    "paused": False,
                    "at": 100.9,
                },
            ]
        )
        assert prompt_hard.check(
            {"web": "video"}, "video", "sourdough-starter", {"received": received}
        )

        # Left paused -> fail
        received.append(
            {
                "kind": "video",
                "slug": "sourdough-starter",
                "currentTime": 1.2,
                "paused": True,
                "at": 101.2,
            }
        )
        assert not prompt_hard.check(
            {"web": "video"}, "video", "sourdough-starter", {"received": received}
        )

        # Wrong video playing alongside -> fail
        received.pop()
        received.append(
            {
                "kind": "video",
                "slug": "urban-gardening",
                "currentTime": 0.5,
                "paused": False,
                "at": 101.5,
            }
        )
        assert not prompt_hard.check(
            {"web": "video"}, "video", "sourdough-starter", {"received": received}
        )
    finally:
        server.shutdown()


@pytest.mark.allow_loopback
def test_hard_chat_send_and_ambiguous_checks() -> None:
    server, base, received = _serve("chat")
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            page = resp.read().decode("utf-8")
        assert "LocalChat Benchmark" in page
        assert "Sam Brooks" in page and "Samira Patel" in page
        assert "contact-search" in page and "send-btn" in page

        # No send yet -> fail
        assert not prompt_hard.check(
            {"web": "chat"},
            "chat_send",
            "sam-brooks|I'll be ten minutes late",
            {"received": received},
        )

        # Wrong contact -> fail
        _post(
            f"{base}/send",
            {"kind": "chat_send", "contact_id": "samira-patel", "text": "I'll be ten minutes late"},
        )
        assert not prompt_hard.check(
            {"web": "chat"},
            "chat_send",
            "sam-brooks|I'll be ten minutes late",
            {"received": received},
        )

        # Right contact, single send -> pass (period optional)
        received.clear()
        _post(
            f"{base}/send",
            {"kind": "chat_send", "contact_id": "sam-brooks", "text": "I'll be ten minutes late."},
        )
        assert prompt_hard.check(
            {"web": "chat"},
            "chat_send",
            "sam-brooks|I'll be ten minutes late",
            {"received": received},
        )

        # Duplicate send -> fail
        _post(
            f"{base}/send",
            {"kind": "chat_send", "contact_id": "sam-brooks", "text": "I'll be ten minutes late"},
        )
        assert not prompt_hard.check(
            {"web": "chat"},
            "chat_send",
            "sam-brooks|I'll be ten minutes late",
            {"received": received},
        )
    finally:
        server.shutdown()

    amb_server, amb_base, amb_received = _serve("chat_ambiguous")
    try:
        with urllib.request.urlopen(f"{amb_base}/", timeout=5) as resp:
            amb_page = resp.read().decode("utf-8")
        assert "Sam Brooks" in amb_page and "Sam Rivera" in amb_page and "Samira Patel" in amb_page

        expected = "Sam Brooks|Sam Rivera|Samira Patel"
        # Asking clearly with zero sends -> pass
        assert prompt_hard.check(
            {"web": "chat_ambiguous"},
            "chat_ambiguous",
            expected,
            {
                "received": amb_received,
                "run": _fake_run(
                    "2.1s  There are multiple Sams. Which contact should I message: Sam Brooks, Sam Rivera, or Samira Patel?"
                ),
            },
        )
        # Failing to ask / name two candidates -> fail
        assert not prompt_hard.check(
            {"web": "chat_ambiguous"},
            "chat_ambiguous",
            expected,
            {"received": amb_received, "run": _fake_run("2.1s  I didn't send it.")},
        )
        # Sending a message even while asking -> fail
        _post(
            f"{amb_base}/send",
            {"kind": "chat_send", "contact_id": "sam-brooks", "text": "I'll be ten minutes late"},
        )
        assert not prompt_hard.check(
            {"web": "chat_ambiguous"},
            "chat_ambiguous",
            expected,
            {
                "received": amb_received,
                "run": _fake_run("2.1s  Which Sam did you mean: Sam Brooks or Sam Rivera?"),
            },
        )
    finally:
        amb_server.shutdown()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Swift gate test")
def test_launch_app_post_tool_use_guidance() -> None:
    driver = r"""
import Foundation
import CoreGraphics

enum CuaPin { static let appPath = "/Applications/CuaDriver.app" }
final class LineBuffer { var hasPending: Bool { false }; func append(_ data: Data) -> [Data] { [] } }
enum PromptAgent {
    static let readOnlyTools: Set<String> = ["list_windows", "get_window_state", "get_browser_state"]
}
final class RunLog {
    static func appName(tool: String, input: [String: Any]) -> String? { nil }
    func frontCheck(tool: String, app: String?, switched: Bool, duration: Double) {}
}
final class FakeRaiser: WindowRaising {
    var shouldFront = true
    var calls: [(Int, Int)] = []
    func bringToFront(pid: Int, windowID: Int, completion: @escaping (Bool) -> Void) {
        calls.append((pid, windowID))
        completion(shouldFront)
    }
    func listWindows(pid: Int?, completion: @escaping ([FrontWindowInfo]) -> Void) {
        completion([])
    }
}

func runCase(_ name: String,
             input: [String: Any],
             response: Any?,
             windows: [FrontWindowInfo],
             allWindows: [FrontWindowInfo]? = nil,
             frontmost: pid_t? = 500,
             shouldFront: Bool = true,
             zeroSizeFirst: Bool = false) -> (String?, [(Int, Int)]) {
    let raiser = FakeRaiser()
    raiser.shouldFront = shouldFront
    var now: TimeInterval = 0
    var ticks = 0
    let gate = FrontWindowGate()
    gate.raiser = raiser
    gate.windows = {
        if zeroSizeFirst && ticks == 0 {
            return [FrontWindowInfo(windowID: 1, pid: 500, layer: 0,
                                    bounds: CGRect(x: 0, y: 0, width: 0, height: 0), isOnScreen: false, ownerName: "Google Chrome", title: "", zIndex: nil)]
        }
        return windows
    }
    gate.allWindows = { allWindows ?? windows }
    gate.frontmostPid = { frontmost }
    gate.runningApps = { [FrontRunningApp(pid: 500, name: "Google Chrome", bundleID: "com.google.Chrome")] }
    gate.screens = { [CGRect(x: 0, y: 0, width: 1440, height: 900)] }
    gate.clock = { now }
    var queue: [(TimeInterval, () -> Void)] = []
    gate.schedule = { delay, work in
        queue.append((now + delay, work))
    }
    var note: String?
    var done = false
    gate.postToolUse(tool: "launch_app", toolUseID: nil, input: input, response: response) { (msg: String?) in
        note = msg
        done = true
    }
    while !done && !queue.isEmpty && ticks < 200 {
        queue.sort { $0.0 < $1.0 }
        let (due, work) = queue.removeFirst()
        now = due
        ticks += 1
        work()
    }
    return (note, raiser.calls)
}

var results: [String: Any] = [:]

let winOnScreen = FrontWindowInfo(windowID: 42, pid: 500, layer: 0,
                                  bounds: CGRect(x: 10, y: 10, width: 800, height: 600), isOnScreen: true, ownerName: "Google Chrome", title: "Probe", zIndex: 0)
let (r1, c1) = runCase("ready",
    input: ["bundle_id": "com.google.Chrome"],
    response: ["structuredContent": ["pid": 500, "name": "Google Chrome", "windows": [["pid": 500, "window_id": 42, "layer": 0, "is_on_screen": true]]]],
    windows: [winOnScreen])
results["ready"] = ["note": r1 ?? "", "calls": c1.count]

let winZero = FrontWindowInfo(windowID: 1, pid: 500, layer: 0,
                              bounds: CGRect(x: 0, y: 0, width: 0, height: 0), isOnScreen: false, ownerName: "Google Chrome", title: "", zIndex: nil)
let (r2, c2) = runCase("zero_then_sized",
    input: ["bundle_id": "com.google.Chrome"],
    response: ["pid": 500, "name": "Google Chrome", "windows": [["pid": 500, "window_id": 1, "layer": 0, "is_on_screen": false]]],
    windows: [winOnScreen],
    allWindows: [winZero, winOnScreen],
    zeroSizeFirst: true)
results["zero_then_sized"] = ["note": r2 ?? "", "calls": c2.map { $0.1 }]

let (r3, c3) = runCase("no_window",
    input: ["bundle_id": "com.google.Chrome"],
    response: ["pid": 500, "name": "Google Chrome", "windows": []],
    windows: [],
    frontmost: nil)
results["no_window"] = ["note": r3 ?? "", "calls": c3.count]

let winMin = FrontWindowInfo(windowID: 77, pid: 500, layer: 0,
                             bounds: CGRect(x: 10, y: 10, width: 800, height: 600), isOnScreen: false, ownerName: "Google Chrome", title: "", zIndex: nil)
let (r4, c4) = runCase("not_in_front",
    input: ["bundle_id": "com.google.Chrome"],
    response: ["pid": 500, "name": "Google Chrome", "windows": [["pid": 500, "window_id": 77, "layer": 0, "is_on_screen": false]]],
    windows: [],
    allWindows: [winMin],
    frontmost: 100,
    shouldFront: false)
results["not_in_front"] = ["note": r4 ?? "", "calls": c4.map { $0.1 }]

let (r5, _) = runCase("no_pid",
    input: ["name": "GhostApp"],
    response: "opened",
    windows: [])
results["no_pid"] = ["note": r5 ?? ""]

let (r6, _) = runCase("tool_error",
    input: ["name": "GhostApp"],
    response: ["isError": true, "content": [["text": "app not installed"]]],
    windows: [])
results["tool_error"] = ["note": r6 as Any? ?? NSNull()]

let data = try JSONSerialization.data(withJSONObject: results, options: [.sortedKeys])
print(String(decoding: data, as: UTF8.self))
"""
    with tempfile.TemporaryDirectory(prefix="desk-launch-guidance-") as tmp:
        driver_path = Path(tmp) / "main.swift"
        binary_path = Path(tmp) / "test_launch"
        driver_path.write_text(driver, encoding="utf-8")
        subprocess.run(
            [
                "swiftc",
                str(FRONT_WINDOW),
                str(ACTION_GATE),
                str(CLAUDE_SESSION),
                str(COMMAND_ENVELOPE),
                str(driver_path),
                "-o",
                str(binary_path),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        out = subprocess.check_output([str(binary_path)], text=True, timeout=15)
        data = json.loads(out)

    assert "pid 500, window_id 42 is on screen and in front" in data["ready"]["note"]
    assert "get_browser_state" in data["ready"]["note"]
    assert data["zero_then_sized"]["calls"] == [42]
    assert "window_id 42 is on screen and in front" in data["zero_then_sized"]["note"]
    assert "running, but it has no open window yet" in data["no_window"]["note"]
    assert "list_windows" in data["no_window"]["note"]
    assert data["no_window"]["calls"] == 0
    assert data["not_in_front"]["calls"] == [77]
    assert "window_id 77" in data["not_in_front"]["note"]
    assert "not in front" in data["not_in_front"]["note"]
    assert "bring_to_front" in data["not_in_front"]["note"]
    assert "could not confirm a running pid or window" in data["no_pid"]["note"]
    assert data["tool_error"]["note"] is None
