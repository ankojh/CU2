"""The "What do you want me to do?" bar: PromptAgent against fake ``claude`` and ``cua-driver``.

The behaviour tests compile ``PromptAgent.swift`` with the stubs in
``tests/fixtures/prompt_agent_harness.swift``. They make no model calls, run no real
driver and open no window. The source checks at the end run on every platform.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MAC = REPO_ROOT / "mac" / "DeskAgent"
HARNESS = REPO_ROOT / "tests" / "fixtures" / "prompt_agent_harness.swift"

FAKE_CLAUDE = r"""
import json, os, signal, sys, time

LOG = os.path.join(os.environ["HOME"], "claude.log")

_tool_counter = 0
_message_counter = 0


def log(event, **fields):
    with open(LOG, "a") as handle:
        handle.write(json.dumps({"event": event, "pid": os.getpid(), **fields}) + "\n")


def emit(value):
    sys.stdout.write(json.dumps(value) + "\n")
    sys.stdout.flush()


def say(*blocks, message_id=None):
    # Real stream-json shape: one assistant event per content block, all
    # sharing one message.id.
    global _message_counter
    _message_counter += 1
    mid = message_id if message_id is not None else f"msg-{_message_counter}"
    for block in blocks:
        emit({"type": "assistant", "message": {"id": mid, "content": [block]}})


def tool(short, **args):
    global _tool_counter
    _tool_counter += 1
    return {"type": "tool_use", "id": f"tool-{_tool_counter}",
            "name": "mcp__cua__" + short, "input": args}


def tool_result(use_id, content=None, is_error=False):
    block = {"type": "tool_result", "tool_use_id": use_id, "is_error": is_error}
    if content is not None:
        block["content"] = content
    return block


def results(*blocks):
    emit({"type": "user", "message": {"role": "user", "content": list(blocks)}})


def result(text, subtype="success", is_error=False):
    emit({"type": "result", "subtype": subtype, "is_error": is_error, "result": text})


def late(*_):
    say(tool("scroll"), message_id="late")
    result("late answer")
    log("late")
    os._exit(0)


log("start", at=time.time(), argv=sys.argv[1:], env=dict(os.environ), cwd=os.getcwd())
for line in sys.stdin:
    content = json.loads(line)["message"]["content"]
    log("prompt", content=content)
    if content.startswith("[The owner stopped"):
        content = content.split("]\n\n", 1)[1]
    scenario = content.split()[0]
    if scenario == "ok":
        sys.stdout.write("not json\n")
        first_tool = tool("launch_app", name="Notes")
        first = json.dumps({"type": "assistant", "message": {
            "id": "ok-msg-1", "content": [first_tool]}})
        sys.stdout.write(first[:20])
        sys.stdout.flush()
        time.sleep(0.05)
        sys.stdout.write(first[20:] + "\n")
        second_tool = tool("run_steps", steps=[{"tool": "click", "args": {"name": "New Note"}}])
        say(second_tool, message_id="ok-msg-2")
        say({"type": "text", "text": "Working on it."}, message_id="ok-msg-3")
        results(tool_result(second_tool["id"], "clicked"),
                tool_result(first_tool["id"], "opened"))
        result("Made the note.")
    elif scenario in ("hang", "deaf"):
        signal.signal(signal.SIGTERM, late if scenario == "hang" else signal.SIG_IGN)
        say(tool("launch_app", name="Notes"), message_id="hang-1")
        while True:
            time.sleep(1)
    elif scenario == "error":
        result("The provider is overloaded.", is_error=True)
    elif scenario == "signin":
        result("Not logged in · Please run /login", is_error=True)
    elif scenario == "usage":
        result("You've hit your usage limit · resets 5pm", is_error=True)
    elif scenario == "turns":
        emit({"type": "result", "subtype": "error_max_turns", "is_error": False})
    elif scenario == "exit":
        sys.exit(1)
    elif scenario == "timed":
        a = tool("launch_app", name="Notes")
        say(a, message_id="timed-1")
        time.sleep(0.12)
        results(tool_result(a["id"], "ok"))
        b = tool("run_steps", steps=[{"tool": "click", "args": {"name": "New Note"}}])
        say(b, message_id="timed-2")
        time.sleep(0.08)
        results(tool_result(b["id"], "ok"))
        result("Timed done.")
    elif scenario == "overlap":
        a = tool("launch_app", name="Notes")
        say(a, message_id="ov-1")
        time.sleep(0.30)
        b = tool("type_text", app="Notes", text="hello")
        say(b, message_id="ov-2")
        time.sleep(0.10)
        results(tool_result(b["id"], "typed"))  # out of order: B ends before A
        time.sleep(0.20)
        results(tool_result(a["id"], "opened"))
        result("Overlap done.")
    elif scenario == "roundtrips":
        a = tool("launch_app", name="Notes")
        b = tool("type_text", app="Notes", text="hello")
        say(a, message_id="rt-a")
        say({"type": "text", "text": "thinking"}, message_id="rt-a")
        say(b, message_id="rt-b")
        say({"type": "text", "text": "done"}, message_id="rt-b")
        results(tool_result(b["id"], "typed"), tool_result(a["id"], "opened"))
        result("Round trips done.")
    elif scenario == "noid":
        a = tool("launch_app", name="Notes")
        emit({"type": "assistant", "message": {"content": [a]}})
        emit({"type": "assistant", "message": {"content": [{"type": "text", "text": "middle"}]}})
        b = tool("type_text", app="Notes", text="hello")
        emit({"type": "assistant", "message": {"content": [b]}})
        results(tool_result(a["id"], "opened"), tool_result(b["id"], "typed"))
        result("No ids done.")
    elif scenario == "toolerror":
        a = tool("click", app="Notes", name="Save")
        say(a, message_id="err-1")
        results(tool_result(a["id"], content=[{"type": "text", "text": "permission denied"}],
                            is_error=True))
        result("Tool error done.")
    elif scenario == "secret":
        token = content.split()[1]
        a = tool("launch_app", name="Notes",
                 urls=[f"https://example.com/callback?token={token}&next=1"])
        say(a, message_id="sec-1")
        results(tool_result(a["id"], content=f"denied {token}", is_error=True))
        b = tool("type_text", app="Notes", text=f"typed {token}")
        say(b, message_id="sec-2")
        results(tool_result(b["id"], content=f"ok {token}", is_error=False))
        c = tool("click", app=f"Notes \u2013 {token}", name=f"Button {token}", title=f"Window {token}")
        say(c, message_id="sec-3")
        results(tool_result(c["id"], content="ok", is_error=False))
        result(f"Finished {token}")
    elif scenario == "logs":
        a = tool("launch_app", name="Notes",
                 urls=["https://example.com/open?token=ACTIONQUERY456"])
        say(a, message_id="logs-1")
        results(tool_result(a["id"], "opened"))
        b = tool("type_text", app="Notes", text="plain typed words")
        say(b, message_id="logs-2")
        results(tool_result(b["id"], "typed"))
        result("Result at https://example.com/done?token=RESULTQUERY789")
    elif scenario == "apps":
        a = tool("launch_app", name="Notes")
        say(a, message_id="apps-1")
        results(tool_result(a["id"], "ok"))
        b = tool("launch_app", bundle_id="com.apple.Notes")
        say(b, message_id="apps-2")
        results(tool_result(b["id"], "ok"))
        c = tool("click", app="Notes", name="Save", title="WINDOWTITLE_SECRET",
                 window_title="WINDOWTITLE_SECRET")
        say(c, message_id="apps-3")
        results(tool_result(c["id"], "ok"))
        d = tool("click", app="Notes \u2013 SECRETAPPNAME", title="WINDOWTITLE_SECRET")
        say(d, message_id="apps-4")
        results(tool_result(d["id"], "ok"))
        result("Apps done.")
"""

FAKE_DRIVER = r"""
import json, os, sys, time

home = os.environ["CFFIXED_USER_HOME"]
args = sys.argv[1:]
with open(os.path.join(home, "driver.log"), "a") as handle:
    handle.write(json.dumps(args) + "\n")
if args == ["stop"] and os.path.exists(os.path.join(home, "slow_stop")):
    time.sleep(1)
    with open(os.path.join(home, "driver.log"), "a") as handle:
        handle.write(json.dumps(["stop finished", time.time()]) + "\n")
if args[:2] == ["permissions", "status"]:
    granted = not os.path.exists(os.path.join(home, "deny"))
    print(json.dumps({"accessibility": granted, "screen_recording": True}))
"""


def _script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(0o755)


def _wait(check: Callable[[], Any], what: str, timeout: float = 10) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Agent:
    """One harness process with its own home directory, fake CLI and fake driver."""

    def __init__(self, binary: Path, root: Path, **extra_env: str) -> None:
        self.home = root / "home"
        self.support = root / "support"
        self.support.mkdir(parents=True)
        self.driver = root / "Fake.app" / "Contents" / "MacOS" / "cua-driver"
        _script(self.driver, FAKE_DRIVER)
        _script(self.home / ".local" / "bin" / "claude", FAKE_CLAUDE)
        env = {
            "HOME": str(self.home),
            # NSHomeDirectory() ignores HOME; this is what redirects it.
            "CFFIXED_USER_HOME": str(self.home),
            "DA_SUPPORT": str(self.support),
            "PATH": "/usr/bin:/bin",
            # Canaries: none of these may reach the CLI.
            "ANTHROPIC_API_KEY": "canary",
            "ANTHROPIC_AUTH_TOKEN": "canary",
            "OPENAI_API_KEY": "canary",
            "CLAUDE_CODE_OAUTH_TOKEN": "canary",
            **extra_env,
        }
        self.process = subprocess.Popen(
            [str(binary), str(root / "Fake.app")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            text=True,
        )
        self.replies: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.replies.put(line)
        self.replies.put("")

    def send(self, cmd: str, **fields: Any) -> dict[str, Any]:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"cmd": cmd, **fields}) + "\n")
        self.process.stdin.flush()
        reply = self.replies.get(timeout=10)
        assert reply, "the harness exited"
        return dict(json.loads(reply))

    def until(self, check: Callable[[dict[str, Any]], bool], what: str) -> dict[str, Any]:
        def probe() -> dict[str, Any] | None:
            state = self.send("state")
            return state if check(state) else None

        return dict(_wait(probe, what))

    def finish(self, text: str) -> dict[str, Any]:
        self.send("run", text=text)
        return self.until(lambda s: s["phase"] != "running", f"{text!r} to finish")

    def events(self, kind: str) -> list[dict[str, Any]]:
        path = self.home / "claude.log"
        if not path.exists():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
        return [event for event in map(json.loads, lines) if event["event"] == kind]

    def driver_calls(self) -> list[list[str]]:
        path = self.home / "driver.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def ready(self) -> Agent:
        self.send("prepare")
        _wait(lambda: self.events("start"), "the prewarmed CLI")
        return self

    def close(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        finally:
            self.process.kill()
            for event in self.events("start"):
                if _alive(event["pid"]):
                    os.kill(event["pid"], 9)


@pytest.fixture(scope="session")
def harness_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    swiftc = shutil.which("swiftc")
    if sys.platform != "darwin" or swiftc is None:
        pytest.skip("needs macOS with swiftc")
    binary = tmp_path_factory.mktemp("prompt-harness") / "harness"
    built = subprocess.run(
        [
            swiftc,
            "-parse-as-library",
            "-Onone",
            str(MAC / "PromptAgent.swift"),
            str(MAC / "RunLog.swift"),
            str(HARNESS),
            "-o",
            str(binary),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert built.returncode == 0, built.stderr
    return binary


@pytest.fixture
def make_agent(harness_binary: Path, tmp_path: Path) -> Iterator[Callable[..., Agent]]:
    agents: list[Agent] = []

    def make(**env: str) -> Agent:
        agents.append(Agent(harness_binary, tmp_path / str(len(agents)), **env))
        return agents[-1]

    yield make
    for agent in agents:
        agent.close()


@pytest.fixture
def agent(make_agent: Callable[..., Agent]) -> Agent:
    return make_agent().ready()


@pytest.mark.macos
def test_prompt_runs_to_done_and_follow_up_reuses_the_process(agent: Agent) -> None:
    state = agent.finish("ok make a note")
    assert state["phase"] == "done"
    assert state["phases"] == ["running", "done"]
    assert state["steps"] == state["onSteps"] == ["Opening Notes", "Clicking “New Note”"]
    assert state["message"] == "Made the note."
    assert state["prompt"] == "ok make a note"

    agent.send("run", text="  ok again \n", context="The owner is in Notes.")
    state = agent.until(lambda s: s["phase"] == "done", "the follow-up")
    assert state["steps"] == ["Opening Notes", "Clicking “New Note”"], "steps reset per prompt"
    prompts = agent.events("prompt")
    assert [p["content"] for p in prompts] == [
        "ok make a note",
        "ok again\n\n[The owner is in Notes.]",
    ]
    assert len(agent.events("start")) == 1
    assert len({p["pid"] for p in prompts}) == 1


@pytest.mark.macos
def test_launch_arguments_and_environment(agent: Agent) -> None:
    start = agent.events("start")[0]
    argv = start["argv"]

    def value(flag: str) -> str:
        return str(argv[argv.index(flag) + 1])

    assert "-p" in argv and "--strict-mcp-config" in argv and "--no-session-persistence" in argv
    assert value("--tools") == "", "built-in tools must be off"
    assert value("--setting-sources") == ""
    assert value("--input-format") == value("--output-format") == "stream-json"
    assert value("--max-turns") == "80"
    assert value("--allowedTools") == "mcp__cua"
    assert json.loads(value("--mcp-config")) == {
        "mcpServers": {"cua": {"command": str(agent.driver), "args": ["mcp"]}}
    }
    blocked = set(value("--disallowedTools").split(","))
    assert blocked >= {
        f"mcp__cua__{name}"
        for name in (
            "kill_app",
            "clipboard_read",
            "install_extension",
            "install_ffmpeg",
            "start_recording",
            "stop_recording",
            "replay_trajectory",
            "set_config",
            "check_for_update",
            "page",
            "get_accessibility_tree",
        )
    }
    assert "--dangerously-skip-permissions" not in argv
    assert Path(start["cwd"]).resolve() == (agent.support / "prompt").resolve()
    env = start["env"]
    assert "canary" not in env.values()
    assert not [k for k in env if "API_KEY" in k or "TOKEN" in k or k.startswith("ANTHROPIC")]
    assert Path(env["HOME"]).resolve() == agent.home.resolve()


@pytest.mark.macos
def test_stop_ends_the_cli_and_driver_and_ignores_late_events(agent: Agent) -> None:
    agent.send("run", text="hang on the report")
    agent.until(lambda s: s["steps"] == ["Opening Notes"], "the first step")
    pid = agent.events("prompt")[0]["pid"]

    state = agent.send("stop")
    assert (state["phase"], state["message"]) == ("stopped", "Stopped.")
    _wait(lambda: agent.events("late"), "the CLI to emit after SIGTERM")
    _wait(lambda: not _alive(pid), "the CLI to exit")
    _wait(lambda: ["stop"] in agent.driver_calls(), "cua-driver stop")
    time.sleep(0.2)  # let anything already queued on the main thread land
    state = agent.send("state")
    assert state["phase"] == "stopped"
    assert state["message"] == "Stopped."
    assert state["steps"] == ["Opening Notes"]
    assert state["phases"] == ["running", "stopped"]

    assert agent.finish("ok next")["phase"] == "done"
    assert agent.finish("ok after")["phase"] == "done"
    second, third = (p["content"] for p in agent.events("prompt")[1:])
    assert second == (
        "[The owner stopped your previous task part way: hang on the report]\n\nok next"
    )
    assert third == "ok after", "the interruption is mentioned once"


@pytest.mark.macos
def test_prompt_right_after_stop_waits_for_the_driver_to_finish_stopping(agent: Agent) -> None:
    (agent.home / "slow_stop").touch()
    agent.send("run", text="hang")
    agent.until(lambda s: bool(s["steps"]), "the first step")
    agent.send("stop")
    assert agent.send("run", text="ok next")["phase"] == "running"
    assert agent.until(lambda s: s["phase"] != "running", "the queued prompt")["phase"] == "done"
    finished = next(call[1] for call in agent.driver_calls() if call[0] == "stop finished")
    assert agent.events("start")[1]["at"] >= float(finished)
    assert agent.events("prompt")[1]["content"].endswith("ok next")


@pytest.mark.macos
def test_stop_kills_a_cli_that_ignores_sigterm(agent: Agent) -> None:
    agent.send("run", text="deaf")
    agent.until(lambda s: bool(s["steps"]), "the first step")
    pid = agent.events("prompt")[0]["pid"]
    agent.send("stop")
    _wait(lambda: not _alive(pid), "SIGKILL")


@pytest.mark.macos
def test_new_conversation_starts_a_fresh_process(agent: Agent) -> None:
    agent.send("run", text="hang")
    agent.until(lambda s: bool(s["steps"]), "the first step")
    assert agent.send("new")["phase"] == "running", "ignored while running"
    agent.send("stop")

    state = agent.send("new")
    assert (state["phase"], state["steps"], state["message"], state["prompt"]) == (
        "idle",
        [],
        "",
        "",
    )
    assert agent.finish("ok fresh")["phase"] == "done"
    first, second = agent.events("prompt")
    assert first["pid"] != second["pid"]
    assert second["content"] == "ok fresh", "a new conversation forgets the interruption"

    agent.send("new")
    assert agent.finish("ok fresher")["phase"] == "done"
    assert agent.events("prompt")[-1]["pid"] != second["pid"]


@pytest.mark.macos
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("error", "The provider is overloaded."),
        (
            "signin",
            "Claude Code isn't signed in. Open Terminal, run claude, and sign in. Then try again.",
        ),
        ("usage", "You've hit your usage limit · resets 5pm"),
        ("turns", "This took too many steps, so I stopped. Try a smaller request."),
        ("exit", "Claude Code stopped unexpectedly. Try again."),
    ],
)
def test_failures_explain_themselves_and_the_next_prompt_works(
    agent: Agent, scenario: str, expected: str
) -> None:
    state = agent.finish(scenario)
    assert (state["phase"], state["message"]) == ("failed", expected)
    state = agent.finish("ok recover")
    assert (state["phase"], state["message"]) == ("done", "Made the note.")
    first, second = agent.events("prompt")
    assert first["pid"] != second["pid"]


@pytest.mark.macos
def test_empty_and_overlapping_prompts_are_ignored(agent: Agent) -> None:
    for text in ("", "  \n "):
        state = agent.send("run", text=text)
        assert (state["phase"], state["phases"]) == ("idle", [])

    agent.send("run", text="hang first")
    agent.until(lambda s: bool(s["steps"]), "the first step")
    state = agent.send("run", text="ok second")
    assert (state["phase"], state["prompt"]) == ("running", "hang first")
    assert state["steps"] == ["Opening Notes"]
    assert [p["content"] for p in agent.events("prompt")] == ["hang first"]


@pytest.mark.macos
def test_missing_access_starts_nothing_until_granted(make_agent: Callable[..., Agent]) -> None:
    agent = make_agent()
    deny = agent.home / "deny"
    deny.touch()
    agent.send("prepare")
    agent.until(lambda s: s["hasAccess"] is False, "the access check")
    assert agent.events("start") == []

    deny.unlink()
    agent.send("refreshAccess")
    agent.until(lambda s: s["hasAccess"] is True, "access")
    _wait(lambda: agent.events("start"), "the prewarmed CLI")
    assert agent.finish("ok")["phase"] == "done"


@pytest.mark.macos
def test_unverified_driver_is_never_run(make_agent: Callable[..., Agent]) -> None:
    agent = make_agent(DA_BAD_DRIVER="1")
    agent.send("prepare")
    time.sleep(0.2)
    state = agent.send("run", text="ok")
    assert state["phase"] == "failed"
    assert "Cua Driver" in state["message"]
    assert agent.events("start") == [] and agent.driver_calls() == []


@pytest.mark.macos
def test_line_buffer_handles_split_and_multiple_lines(make_agent: Callable[..., Agent]) -> None:
    out = make_agent().send("lines", chunks=['{"a"', ":1}", "\nx\n\ny", "z\n", "tail"])
    assert out["lines"] == [[], [], ['{"a":1}', "x", ""], ["yz"], []]


@pytest.mark.macos
def test_describe_labels_run_steps_in_both_shapes(make_agent: Callable[..., Agent]) -> None:
    agent = make_agent()

    def labels(tool: str, **args: Any) -> list[str]:
        return list(agent.send("describe", tool=tool, input=args)["labels"])

    assert labels(
        "run_steps",
        steps=[
            {"tool": "click", "args": {"role": "button", "name": "Save"}},
            {"tool": "type_text", "text": "hello"},
            {"tool": "get_config"},
        ],
    ) == ["Clicking “Save”", "Typing “hello”"]
    assert labels(
        "run_steps",
        steps=[
            {"click": {"role": "button", "name": "Save"}, "expect": {"name": "Saved"}},
            {"press_key": {"key": "return"}, "wait_for": {"name": "Done"}},
            {"hotkey": {"keys": ["cmd", "n"]}},
            {"wait_for": {"name": "only"}},
        ],
    ) == ["Clicking “Save”", "Pressing return", "Pressing cmd+n"]
    assert labels("run_steps") == []
    assert labels("launch_app", bundle_id="com.apple.notes") == ["Opening Notes"]
    assert labels("launch_app", urls=["https://example.com"]) == ["Opening https://example.com"]
    assert labels("type_text", text="a" * 100) == [f"Typing “{'a' * 60}…”"]


# Source checks: these need no Mac.


def test_prompt_sources_are_in_the_app_target() -> None:
    project = (REPO_ROOT / "mac/DeskAgent.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    for name in ("PromptAgent.swift", "PromptBar.swift"):
        assert (MAC / name).is_file()
        assert f"path = {name};" in project
        # Declared as a build file, and listed in a Sources build phase.
        assert f"/* {name} in Sources */ = {{isa = PBXBuildFile;" in project
        assert f"/* {name} in Sources */," in project


def _app_source() -> str:
    return (MAC / "App.swift").read_text(encoding="utf-8")


def test_app_exit_stop_is_limited_to_controlled_pids() -> None:
    source = _app_source()
    assert source.count('reason: "app_exit"') == 1
    observer = source[source.index("NSWorkspace.didTerminateApplicationNotification") :]
    observer = observer[: observer.index('reason: "app_exit"')]
    assert "self.controlledPIDs.contains(app.processIdentifier) else { return }" in observer
    assert "controlledPIDs.insert(pid)" in source
    assert "controlledPIDs = []" in source


def test_idle_stop_returns_before_latching() -> None:
    source = _app_source()
    body = source[source.index("func signalStopImmediately(reason: String)") :]
    guard = body.index("guard sessionStarted || bridge != nil else { return }")
    assert guard < body.index("stopLatched = true")


def test_ask_mode_exists() -> None:
    source = _app_source()
    branch = source.index('firstIndex(of: "--ask")')
    assert branch < source.index("PromptCommand.run(") < source.index("NSApplication.shared")
    assert "enum PromptCommand" in source


# RunLog, state-file, privacy and timing tests. The harness tests need macOS.


def _run_files(agent: Agent) -> list[Path]:
    runs = agent.support / "runs"
    if not runs.is_dir():
        return []
    return sorted(runs.glob("*.jsonl"))


def _read_log(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n"), f"{path} is missing a final newline"
    lines = text.splitlines()
    assert lines, f"{path} is empty"
    events = [json.loads(line) for line in lines]
    for event in events:
        assert isinstance(event, dict)
        assert isinstance(event.get("event"), str)
        assert isinstance(event.get("at"), (int, float))
    return events


def _latest_log(agent: Agent) -> Path:
    files = _run_files(agent)
    assert files, "no run log was written"
    return max(files, key=lambda p: (p.stat().st_mtime_ns, p.name))


def _state_files(agent: Agent) -> list[Path]:
    run_dir = agent.support / "run"
    if not run_dir.is_dir():
        return []
    return sorted(run_dir.glob("prompt-state-*.json"))


def _run_measured(agent: Agent, text: str) -> tuple[dict[str, Any], float]:
    started = time.monotonic()
    agent.send("run", text=text)
    deadline = started + 10
    while True:
        state = agent.send("state")
        if state["phase"] != "running":
            break
        if time.monotonic() > deadline:
            raise AssertionError(f"{text!r} did not finish")
        time.sleep(0.002)
    return state, time.monotonic() - started


def _union_length(intervals: list[tuple[float, float]]) -> float:
    total = 0.0
    current_start: float | None = None
    current_end: float | None = None
    for start, end in sorted(intervals):
        if current_end is None or start > current_end:
            if current_end is not None:
                total += current_end - current_start  # type: ignore[operator]
            current_start, current_end = start, end
        else:
            current_end = max(current_end, end)
    if current_end is not None:
        total += current_end - current_start  # type: ignore[operator]
    return total


@pytest.mark.macos
def test_run_log_directory_and_file_permissions(agent: Agent) -> None:
    state = agent.finish("ok")
    assert state["phase"] == "done"
    runs = agent.support / "runs"
    assert runs.is_dir()
    assert stat.S_IMODE(runs.stat().st_mode) == 0o700
    files = _run_files(agent)
    assert len(files) == 1
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600
    events = _read_log(files[0])
    assert events[0]["event"] == "run_start"
    assert events[-1]["event"] == "result"
    assert files[0].name.endswith(".jsonl")
    assert len(files[0].stem.split("-")) >= 6  # date plus a UUID


@pytest.mark.macos
def test_run_log_retains_newest_50_runs(make_agent: Callable[..., Agent]) -> None:
    agent = make_agent()
    directory = agent.support / "retention-runs"
    agent.send("runlogNew", dir=str(directory), now=10.0)
    created: list[str] = []
    seen: set[str] = set()
    for index in range(52):
        agent.send("runlogStart", chars=3, model="haiku")
        agent.send("runlogEnd", outcome="done", ok=True, messageChars=3)
        agent.send("runlogFlush")
        files = {path.name for path in directory.glob("*.jsonl")}
        new = files - seen
        assert len(new) == 1, f"run {index}: {sorted(new)}"
        name = next(iter(new))
        created.append(name)
        # Give older files strictly ordered, low mtimes so retention cannot
        # depend on filesystem timestamp resolution.
        when = 1_000_000 + index
        os.utime(directory / name, (when, when))
        seen = files
    remaining = {path.name for path in directory.glob("*.jsonl")}
    assert len(remaining) == 50
    assert remaining == set(created[-50:])
    assert created[0] not in remaining and created[1] not in remaining


@pytest.mark.macos
def test_injected_clock_timings_are_monotonic_and_add_up(
    make_agent: Callable[..., Agent],
) -> None:
    agent = make_agent()
    directory = agent.support / "clock-runs"
    agent.send("runlogNew", dir=str(directory), now=1000.0)
    agent.send("runlogStart", input="typed", chars=7, model="haiku")
    agent.send("runlogClock", at=1000.5)
    agent.send("runlogMessage", chars=7)
    agent.send("runlogClock", at=1001.0)
    agent.send("runlogModelOutput", messageID="m1", tools=1)
    agent.send("runlogClock", at=1001.5)
    agent.send("runlogModelOutput", messageID="m1", tools=1)
    agent.send("runlogClock", at=1002.0)
    assert agent.send("runlogActionStart", id="a", tool="click", app="Notes")["id"] == "a"
    agent.send("runlogClock", at=1002.25)
    assert agent.send("runlogActionStart", id="b", tool="type_text", app="Notes")["id"] == "b"
    agent.send("runlogClock", at=1004.0)
    agent.send("runlogActionEnd", id="a", ok=True, errorChars=0)
    agent.send("runlogClock", at=1005.0)
    agent.send("runlogActionEnd", id="b", ok=False, errorChars=5)
    agent.send("runlogClock", at=1006.0)
    agent.send("runlogEnd", outcome="done", ok=True, messageChars=10)
    summary = agent.send("runlogSummary", dir=str(directory))
    assert summary["found"] is True
    assert summary["outcome"] == "done"
    assert summary["total"] == pytest.approx(6.0)
    assert summary["firstAction"] == pytest.approx(2.0)
    assert summary["modelTime"] == pytest.approx(3.0)
    assert summary["actionTime"] == pytest.approx(3.0)
    assert summary["modelTime"] + summary["actionTime"] == pytest.approx(summary["total"])
    assert summary["roundTrips"] == 1
    steps = summary["steps"]
    assert [step["tool"] for step in steps] == ["click", "type_text"]
    assert [step["app"] for step in steps] == ["Notes", "Notes"]
    assert steps[0]["start"] == pytest.approx(2.0)
    assert steps[0]["duration"] == pytest.approx(2.0)
    assert steps[1]["start"] == pytest.approx(2.25)
    assert steps[1]["duration"] == pytest.approx(2.75)
    files = list(directory.glob("*.jsonl"))
    assert len(files) == 1
    events = _read_log(files[0])
    times = [event["at"] for event in events]
    assert times == sorted(times)
    assert [event["event"] for event in events].count("round_trip") == 1
    assert [event["event"] for event in events].count("first_output") == 1
    assert [event["at"] for event in events] == [
        1000.0,
        1000.5,
        1001.0,
        1001.0,
        1002.0,
        1002.25,
        1004.0,
        1005.0,
        1006.0,
    ]


@pytest.mark.macos
def test_timing_split_matches_wall_time_and_known_action_sleeps(agent: Agent) -> None:
    state, wall = _run_measured(agent, "timed")
    assert (state["phase"], state["message"]) == ("done", "Timed done.")
    summary = agent.send("runlogSummary")
    assert summary["found"] is True
    assert summary["outcome"] == "done"
    total = summary["total"]
    assert abs(total - wall) <= 0.05, f"log total {total:.3f}s vs wall {wall:.3f}s"
    assert summary["modelTime"] + summary["actionTime"] == pytest.approx(total, abs=1e-9)
    assert abs((summary["modelTime"] + summary["actionTime"]) - wall) <= 0.05
    assert summary["modelTime"] >= 0 and summary["actionTime"] >= 0
    assert summary["actionTime"] == pytest.approx(0.20, abs=0.08)
    assert summary["roundTrips"] == 2
    events = _read_log(_latest_log(agent))
    assert [event["event"] for event in events].count("round_trip") == 2
    times = [event["at"] for event in events]
    assert times == sorted(times)
    t0 = next(event["at"] for event in events if event["event"] == "run_start")
    assert max(times) - t0 == pytest.approx(total, abs=1e-9)
    steps = summary["steps"]
    assert [step["tool"] for step in steps] == ["launch_app", "run_steps"]
    assert [step["app"] for step in steps] == ["Notes", None]
    assert steps[0]["duration"] == pytest.approx(0.12, abs=0.08)
    assert steps[1]["duration"] == pytest.approx(0.08, abs=0.08)


@pytest.mark.macos
def test_overlapping_actions_matched_by_id_counted_once(agent: Agent) -> None:
    state, wall = _run_measured(agent, "overlap")
    assert state["phase"] == "done"
    summary = agent.send("runlogSummary")
    events = _read_log(_latest_log(agent))
    starts = [event for event in events if event["event"] == "action_start"]
    ends = [event for event in events if event["event"] == "action_end"]
    assert len(starts) == len(ends) == 2
    start_by_id = {event["id"]: event for event in starts}
    end_by_id = {event["id"]: event for event in ends}
    assert set(start_by_id) == set(end_by_id)
    a = next(event for event in starts if event["tool"] == "launch_app")
    b = next(event for event in starts if event["tool"] == "type_text")
    assert a["app"] == "Notes" and b["app"] == "Notes"
    assert end_by_id[a["id"]]["tool"] == "launch_app"
    assert end_by_id[b["id"]]["tool"] == "type_text"
    assert a["at"] < b["at"] < end_by_id[b["id"]]["at"] < end_by_id[a["id"]]["at"]
    assert b["at"] < end_by_id[a["id"]]["at"], "the intervals overlap"
    assert end_by_id[b["id"]]["at"] < end_by_id[a["id"]]["at"], "results arrive out of order"
    intervals = [(start_by_id[key]["at"], end_by_id[key]["at"]) for key in start_by_id]
    union = _union_length(intervals)
    steps = summary["steps"]
    assert [step["tool"] for step in steps] == ["launch_app", "type_text"]
    assert [step["app"] for step in steps] == ["Notes", "Notes"]
    assert summary["actionTime"] == pytest.approx(union, abs=1e-6)
    assert summary["actionTime"] == pytest.approx(0.60, abs=0.12)
    assert sum(step["duration"] for step in steps) == pytest.approx(0.70, abs=0.15)
    assert sum(step["duration"] for step in steps) - summary["actionTime"] > 0.05
    assert summary["modelTime"] + summary["actionTime"] == pytest.approx(summary["total"], abs=1e-9)
    assert abs(summary["total"] - wall) <= 0.05


@pytest.mark.macos
def test_stop_log_writes_interrupt_and_stopped_result(agent: Agent) -> None:
    agent.send("run", text="hang")
    agent.until(lambda state: state["steps"] == ["Opening Notes"], "the first step")
    state = agent.send("stop")
    assert (state["phase"], state["message"]) == ("stopped", "Stopped.")
    events = _read_log(_latest_log(agent))
    kinds = [event["event"] for event in events]
    assert kinds[0] == "run_start"
    assert kinds[-1] == "result"
    assert "interrupt" in kinds
    assert kinds.index("interrupt") < kinds.index("result")
    assert kinds.count("result") == 1
    assert [event["at"] for event in events] == sorted(event["at"] for event in events)
    result = events[-1]
    assert (result["outcome"], result["ok"]) == ("stopped", False)
    assert result["run"] == events[0]["run"]
    assert result["message_chars"] == len("Stopped.")


@pytest.mark.macos
@pytest.mark.parametrize("scenario", ["error", "exit"])
def test_failure_log_writes_a_complete_failed_result(agent: Agent, scenario: str) -> None:
    state = agent.finish(scenario)
    assert state["phase"] == "failed"
    events = _read_log(_latest_log(agent))
    kinds = [event["event"] for event in events]
    assert kinds[0] == "run_start"
    assert kinds[-1] == "result"
    assert kinds.count("result") == 1
    assert [event["at"] for event in events] == sorted(event["at"] for event in events)
    result = events[-1]
    assert (result["outcome"], result["ok"]) == ("failed", False)
    assert result["run"] == events[0]["run"]


@pytest.mark.macos
def test_unwritable_log_directory_does_not_break_a_run(
    make_agent: Callable[..., Agent],
) -> None:
    agent = make_agent().ready()
    (agent.support / "runs").write_text("not a directory\n", encoding="utf-8")
    state = agent.finish("ok")
    assert (state["phase"], state["message"]) == ("done", "Made the note.")
    assert state["steps"] == ["Opening Notes", "Clicking “New Note”"]
    assert _run_files(agent) == []


@pytest.mark.macos
def test_last_run_table_reports_steps_timings_and_round_trips(agent: Agent) -> None:
    state = agent.finish("ok")
    assert state["phase"] == "done"
    table = agent.send("runlogTable")["table"]
    summary = agent.send("runlogSummary")
    assert summary["found"] is True
    assert summary["outcome"] == "done"
    assert summary["roundTrips"] == 3
    lines = table.splitlines()
    assert lines[0] == f"Last run: {summary['file']}"
    assert "Outcome: done" in lines
    assert f"Total: {summary['total']:.3f} s" in table
    assert f"Time to first action: {summary['firstAction']:.3f} s" in table
    assert "Steps:" in lines
    assert "launch_app" in table and "Notes" in table and "run_steps" in table
    for step in summary["steps"]:
        assert f"{step['start']:.3f} s  {step['duration']:.3f} s" in table
    assert f"Model time: {summary['modelTime']:.3f} s" in table
    assert f"Action time: {summary['actionTime']:.3f} s" in table
    assert "Model round trips: 3" in lines
    events = _read_log(_latest_log(agent))
    assert [event["event"] for event in events].count("round_trip") == 3


@pytest.mark.macos
def test_secret_never_appears_in_any_run_log(agent: Agent) -> None:
    token = "TOPSECRET7f3a9c2e5b1d4a6f"
    state = agent.finish(f"secret {token}")
    assert state["phase"] == "done"
    files = _run_files(agent)
    assert len(files) == 1
    raw = files[0].read_text(encoding="utf-8")
    assert token not in raw
    assert "token=" not in raw
    assert "https://" not in raw
    assert "Finished" not in raw
    assert "typed " not in raw
    assert "denied " not in raw
    events = _read_log(files[0])
    for event in events:
        assert "text" not in event
        assert "url" not in event and "urls" not in event
        assert "title" not in event and "window_title" not in event
        if event["event"] == "run_start":
            assert event["input"] == "typed"
        if event["event"] == "result":
            assert "message" not in event
        if event["event"] == "message":
            assert "text" not in event
    starts = [event for event in events if event["event"] == "action_start"]
    ends = [event for event in events if event["event"] == "action_end"]
    assert [event["tool"] for event in starts] == ["launch_app", "type_text", "click"]
    assert [event["app"] for event in starts] == ["Notes", "Notes", None]
    assert set(event["id"] for event in starts) == set(event["id"] for event in ends)
    assert ends[0]["ok"] is False
    assert ends[0]["error_chars"] == len(f"denied {token}")
    assert ends[1]["ok"] is True and ends[1]["error_chars"] == 0
    assert ends[2]["ok"] is True and ends[2]["error_chars"] == 0
    # Nothing anywhere under the support directory may carry the secret.
    for path in agent.support.rglob("*"):
        if path.is_file():
            content = path.read_text(encoding="utf-8", errors="ignore")
            assert token not in content, f"secret leaked into {path}"
    table = agent.send("runlogTable")["table"]
    assert token not in table


@pytest.mark.macos
def test_log_text_mode_sanitizes_urls_and_keeps_queries_out(
    make_agent: Callable[..., Agent],
) -> None:
    agent = make_agent(DESKAGENT_LOG_TEXT="1").ready()
    state = agent.finish("logs https://example.com/prompt?token=PROMPTQUERY123")
    assert state["phase"] == "done"
    events = _read_log(_latest_log(agent))
    start = next(event for event in events if event["event"] == "run_start")
    message = next(event for event in events if event["event"] == "message")
    result = events[-1]
    assert start["text"] == "logs https://example.com"
    assert message["text"] == "logs https://example.com"
    assert result["message"] == "Result at https://example.com"
    raw = _latest_log(agent).read_text(encoding="utf-8")
    for secret in (
        "PROMPTQUERY123",
        "ACTIONQUERY456",
        "RESULTQUERY789",
        "token=",
        "plain typed words",
    ):
        assert secret not in raw
    assert "example.com" in raw
    assert (
        agent.send("sanitize", text="see https://example.com/a/b?q=1 end")["text"]
        == "see https://example.com end"
    )


@pytest.mark.macos
def test_app_names_are_validated_and_window_titles_never_logged(
    make_agent: Callable[..., Agent],
) -> None:
    agent = make_agent().ready()

    def app_name(tool: str, **input: Any) -> Any:
        return agent.send("appName", tool=tool, input=input)["name"]

    assert app_name("click", app="Notes \u2013 SECRET") is None
    assert app_name("launch_app", name="Notes \u2013 SECRET") is None
    assert app_name("launch_app", name="Notes") == "Notes"
    assert app_name("launch_app", bundle_id="com.apple.Notes") == "Notes"
    assert app_name("launch_app", name="/System/Applications/Notes.app") == "Notes"
    assert (
        app_name(
            "click",
            app="Notes",
            title="WINDOWTITLE_SECRET",
            window_title="WINDOWTITLE_SECRET",
        )
        == "Notes"
    )
    assert app_name("click", app="https://example.com/path?token=QUERYSECRET") is None
    running = agent.send("runningApp")
    if running.get("pid"):
        assert app_name("click", pid=running["pid"]) == running["name"]
        assert app_name("run_steps", pid=running["pid"]) == running["name"]

    state = agent.finish("apps")
    assert state["phase"] == "done"
    events = _read_log(_latest_log(agent))
    starts = [event for event in events if event["event"] == "action_start"]
    assert [event["app"] for event in starts] == ["Notes", "Notes", "Notes", None]
    assert [event["tool"] for event in starts] == [
        "launch_app",
        "launch_app",
        "click",
        "click",
    ]
    raw = _latest_log(agent).read_text(encoding="utf-8")
    assert "WINDOWTITLE_SECRET" not in raw
    assert "SECRETAPPNAME" not in raw


@pytest.mark.macos
def test_model_change_is_logged_only_during_an_active_run(
    make_agent: Callable[..., Agent],
) -> None:
    agent = make_agent().ready()
    state = agent.send("model", value="sonnet")
    assert state["model"] == "sonnet"
    assert agent.send("runlogTable")["table"] == "No runs recorded."
    assert agent.finish("ok")["phase"] == "done"
    first_events = _read_log(_latest_log(agent))
    first_start = next(event for event in first_events if event["event"] == "run_start")
    assert first_start["model"] == "sonnet"
    assert not any(event["event"] == "model_change" for event in first_events)

    before = set(_run_files(agent))
    assert agent.send("model", value="haiku")["model"] == "haiku"
    assert agent.finish("ok")["phase"] == "done"
    new_files = set(_run_files(agent)) - before
    assert len(new_files) == 1
    second_events = _read_log(next(iter(new_files)))
    second_start = next(event for event in second_events if event["event"] == "run_start")
    assert second_start["model"] == "haiku"
    assert not any(event["event"] == "model_change" for event in second_events)

    agent.send("run", text="hang")
    agent.until(lambda state: bool(state["steps"]), "the first step")
    assert agent.send("model", value="sonnet")["model"] == "sonnet"
    assert agent.send("stop")["phase"] == "stopped"
    events = _read_log(_latest_log(agent))
    changes = [event for event in events if event["event"] == "model_change"]
    assert len(changes) == 1
    assert (changes[0]["model"], changes[0]["from"]) == ("sonnet", "haiku")
    kinds = [event["event"] for event in events]
    assert kinds.index("model_change") < kinds.index("interrupt") < kinds.index("result")


@pytest.mark.macos
def test_prompt_state_files_are_per_process_and_removed(make_agent: Callable[..., Agent]) -> None:
    agent = make_agent().ready()
    assert _state_files(agent) == []
    agent.send("run", text="hang")
    agent.until(lambda state: bool(state["steps"]), "the first step")
    state_file = agent.support / "run" / f"prompt-state-{agent.process.pid}.json"
    _wait(lambda: state_file.is_file(), "the per-process prompt state file")
    payload = json.loads(state_file.read_text(encoding="utf-8"))
    assert payload["pid"] == agent.process.pid
    assert payload["running"] is True
    events = _read_log(_latest_log(agent))
    run_start = next(event for event in events if event["event"] == "run_start")
    assert payload["run"] == run_start["run"]
    assert stat.S_IMODE((agent.support / "run").stat().st_mode) == 0o700
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    assert agent.send("stop")["phase"] == "stopped"
    assert not state_file.exists()
    assert _state_files(agent) == []
    assert agent.send("new")["phase"] == "idle"
    assert _state_files(agent) == []

    assert agent.finish("ok")["phase"] == "done"
    assert _state_files(agent) == []
    assert agent.finish("error")["phase"] == "failed"
    assert _state_files(agent) == []

    agent.send("run", text="hang")
    agent.until(lambda state: bool(state["steps"]), "the shutdown run's first step")
    _wait(lambda: bool(_state_files(agent)), "the state file before shutdown")
    agent.send("shutdown")
    assert _state_files(agent) == []


@pytest.mark.macos
def test_round_trips_count_distinct_message_ids(agent: Agent) -> None:
    state = agent.finish("roundtrips")
    assert state["phase"] == "done"
    events = _read_log(_latest_log(agent))
    trips = [event for event in events if event["event"] == "round_trip"]
    assert len(trips) == 2
    assert [event["tools"] for event in trips] == [1, 1]
    assert len([event for event in events if event["event"] == "first_output"]) == 1
    assert agent.send("runlogSummary")["roundTrips"] == 2


@pytest.mark.macos
def test_round_trips_count_each_assistant_event_without_message_id(agent: Agent) -> None:
    state = agent.finish("noid")
    assert state["phase"] == "done"
    events = _read_log(_latest_log(agent))
    trips = [event for event in events if event["event"] == "round_trip"]
    assert len(trips) == 3
    assert [event["tools"] for event in trips] == [1, 0, 1]
    assert len([event for event in events if event["event"] == "first_output"]) == 1
    assert agent.send("runlogSummary")["roundTrips"] == 3


@pytest.mark.macos
def test_tool_error_result_logs_status_and_length_only(agent: Agent) -> None:
    state = agent.finish("toolerror")
    assert state["phase"] == "done"
    events = _read_log(_latest_log(agent))
    ends = [event for event in events if event["event"] == "action_end"]
    assert len(ends) == 1
    assert ends[0]["ok"] is False
    assert ends[0]["error_chars"] == len("permission denied")
    assert ends[0]["tool"] == "click"
    assert ends[0]["app"] == "Notes"
    assert "permission denied" not in _latest_log(agent).read_text(encoding="utf-8")


# Source checks for RunLog, --last-run and the dev packaging scripts.


def test_run_log_is_in_the_app_target() -> None:
    project = (REPO_ROOT / "mac/DeskAgent.xcodeproj/project.pbxproj").read_text(encoding="utf-8")
    name = "RunLog.swift"
    assert (MAC / name).is_file()
    assert f"path = {name};" in project
    assert f"/* {name} in Sources */ = {{isa = PBXBuildFile;" in project
    assert f"/* {name} in Sources */," in project


def test_last_run_flag_is_beside_ask_before_nsapplication() -> None:
    source = _app_source()
    ask = source.index('firstIndex(of: "--ask")')
    last = source.index('contains("--last-run")')
    app = source.index("let application = NSApplication.shared")
    assert ask < last < app
    branch = source[last:app]
    assert "RunLog.printLastRun()" in branch
    assert "return" in branch


def test_packaging_dev_scripts_static_contract() -> None:
    root = REPO_ROOT / "packaging" / "macos"
    for name in ("dev_identity.sh", "dev_build.sh", "dev_install.sh"):
        path = root / name
        assert path.is_file()
        assert os.access(path, os.X_OK), f"{name} must be executable"
    identity = (root / "dev_identity.sh").read_text(encoding="utf-8")
    lib = (root / "dev_sign_lib.sh").read_text(encoding="utf-8")
    build = (root / "dev_build.sh").read_text(encoding="utf-8")
    install = (root / "dev_install.sh").read_text(encoding="utf-8")
    combined = "\n".join((identity, lib, build, install))
    assert "DeskAgent Local Signing" in identity
    assert "DeskAgent Local Signing" in lib
    assert "login.keychain" not in identity and "login.keychain" not in lib
    assert "set-keychain-settings" not in combined
    assert "run_security()" in lib
    assert 'sleep "$limit"' in lib and "kill -KILL" in lib
    assert "run_security" in identity
    assert "run_security 10 security" in identity or "run_security 15 security" in identity
    assert 'build_root="$dev_build_root"' in build
    assert 'app="$dev_build_app"' in build
    assert 'build_app="$dev_build_app"' in install
    assert 'dev_build_app="${DESKAGENT_BUILD_APP:-$dev_build_root/products/DeskAgent.app}"' in lib
    assert 'for f in "$state_dir"/prompt-state-*.json' in install
    assert 'kill -0 "$pid"' in install
    assert 'rm -f "$f"' in install
