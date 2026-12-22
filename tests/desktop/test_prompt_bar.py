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


def log(event, **fields):
    with open(LOG, "a") as handle:
        handle.write(json.dumps({"event": event, "pid": os.getpid(), **fields}) + "\n")


def emit(value):
    sys.stdout.write(json.dumps(value) + "\n")
    sys.stdout.flush()


def say(*blocks):
    emit({"type": "assistant", "message": {"content": list(blocks)}})


def tool(short, **args):
    return {"type": "tool_use", "name": "mcp__cua__" + short, "input": args}


def result(text, subtype="success", is_error=False):
    emit({"type": "result", "subtype": subtype, "is_error": is_error, "result": text})


def late(*_):
    say(tool("scroll"))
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
        first = json.dumps({"type": "assistant", "message": {"content": [tool("launch_app", name="Notes")]}})
        sys.stdout.write(first[:20])
        sys.stdout.flush()
        time.sleep(0.05)
        sys.stdout.write(first[20:] + "\n")
        say(tool("run_steps", steps=[{"tool": "click", "args": {"name": "New Note"}}]))
        say({"type": "text", "text": "Working on it."})
        result("Made the note.")
    elif scenario in ("hang", "deaf"):
        signal.signal(signal.SIGTERM, late if scenario == "hang" else signal.SIG_IGN)
        say(tool("launch_app", name="Notes"))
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
