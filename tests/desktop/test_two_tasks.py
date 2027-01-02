"""Two tasks at once through the app's own coordinator, window checks and driver connections.

Claude is a script here, so nothing is sent to a model. The rehearsal uses a simulated
driver and opens no windows. The live check drives the real Cua Driver in two disposable
windows; run it only after the owner agreed (see bench/DRIVER_PROBE.md).
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from tests.desktop.test_prompt_bar import (
    FAKE_CLAUDE,
    FAKE_DRIVER,
    Agent,
    _script,
    _wait,
    harness_binary,  # noqa: F401
)

# The scripted Claude starts the driver connection it was given and does what the plan file
# says. A call the app denied, or the driver refused as stale, sent no input: it reads the
# window again and retries. A call without an answer is never sent again.
TWO_TASK_CLAUDE = r"""
import queue, subprocess

_driver = None


class DriverLink:
    def __init__(self):
        config = json.loads(sys.argv[sys.argv.index("--mcp-config") + 1])["mcpServers"]["cua"]
        self.child = subprocess.Popen([config["command"], *config["args"]], text=True,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL)
        self.lines = queue.Queue()
        self.next_id = 0
        threading.Thread(target=self.read, daemon=True).start()
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "two-tasks", "version": "1"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

    def read(self):
        for line in self.child.stdout:
            self.lines.put(line)
        self.lines.put("")

    def send(self, body):
        self.child.stdin.write(json.dumps(body) + "\n")
        self.child.stdin.flush()

    def request(self, method, params):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        while True:
            line = self.lines.get(timeout=10)
            if not line:
                raise OSError("driver connection closed")
            reply = json.loads(line)
            if reply.get("id") == self.next_id:
                return reply


def call(label, short, args, shown=None):
    # Returns (outcome, result). Outcomes: denied, accepted, refused, unknown.
    global _driver
    handle = start_tool(short, args)
    if not handle["allowed"]:
        finish_tool(handle)
        return "denied", handle["reply"]["reason"]
    try:
        if _driver is None:
            _driver = DriverLink()
        log("sent", label=label, tool=short, arguments=handle["effective"], at=time.time())
        reply = _driver.request("tools/call", {"name": short, "arguments": handle["effective"]})
    except (OSError, ValueError, queue.Empty) as error:
        _driver = None
        finish_tool(handle, content="The driver connection closed.", is_error=True)
        return "unknown", repr(error)
    result = reply.get("result") or {"isError": True, "structuredContent": {"code": "rpc_error"}}
    if not result.get("isError"):
        # As Claude Code 2.1.358 does: no hook after an error, the fields as JSON text, and
        # a list with the image first when there is one.
        text = json.dumps(result.get("structuredContent") or {})
        images = [c for c in result.get("content") or [] if c.get("type") == "image"]
        _cu23_post(handle["tool"], "post-" + handle["id"],
                   [*images, {"type": "text", "text": text}] if images else text)
    finish_tool(handle, content=shown or result.get("content") or [],
                is_error=bool(result.get("isError")))
    facts = result.get("structuredContent") or {}
    refused = result.get("isError") or facts.get("status") == "refused"
    return ("refused" if refused else "accepted"), facts


def token_for(label, plan, kind, shown=None):
    outcome, facts = call(label, "get_window_state", {
        "pid": plan["pid"], "window_id": plan["window_id"],
        "include_screenshot": plan["screenshots"], "tree_format": "elements",
        "include_accessibility_tree": True}, shown)
    if outcome != "accepted":
        return None, outcome + ": " + (facts if isinstance(facts, str) else json.dumps(facts)[:300])
    start = ("Note " if kind == "type" else "") + "Fixture " + str(plan["number"]) + " "
    for row in facts.get("elements") or []:
        if any(str(row.get(k) or "").startswith(start) for k in ("label", "title", "description")):
            if row.get("element_token"):
                return row["element_token"], None
    return None, "control not found"


def act(gen, label, plan, step):
    for _ in range(8):
        if is_interrupted(gen):
            return
        token, why = token_for(label, plan, step["do"])
        if token:
            args = {"pid": plan["pid"], "window_id": plan["window_id"], "element_token": token}
            if step["do"] == "type":
                args["text"] = step["text"]
            tool_name = "type_text" if step["do"] == "type" else "click"
            outcome, facts = call(label, tool_name, args)
            if outcome in ("accepted", "unknown"):
                log("act", label=label, do=step["do"], text=step.get("text"), outcome=outcome)
                return
            why = facts if outcome == "denied" else str(facts.get("code"))
            if outcome == "refused" and facts.get("code") != "stale_element_token":
                log("act", label=label, do=step["do"], text=step.get("text"), outcome="refused",
                    reason=why)
                return
        log("retry", label=label, do=step["do"], reason=why)
        time.sleep(0.1)
    log("act", label=label, do=step["do"], text=step.get("text"), outcome="given up")


def keep_busy(gen, label, plan, step, until):
    # One click after the other, or only reads, until the check says it is over. The app sees
    # a plain "read" each time, because looking at the same window again is no lack of progress.
    while not os.path.exists(until) and not is_interrupted(gen):
        token, why = token_for(label, plan, "click", "read")
        outcome = "read"
        if token and step["act"]:
            outcome, why = call(label, "click", {
                "pid": plan["pid"], "window_id": plan["window_id"], "element_token": token})
        log("busy", label=label, outcome=outcome if token else "no token", reason=str(why)[:200])
        time.sleep(step["rest"])


def scenario_twotask(gen, label):
    with open(os.path.join(HOME, "plan_" + label + ".json")) as handle:
        plan = json.load(handle)
    for step in plan["steps"]:
        if is_interrupted(gen):
            return
        shared = os.path.join(HOME, step.get("file", ""))
        if step["do"] == "wait":
            _cu23_wait_file(gen, step["file"])
        elif step["do"] == "share":
            token = None
            for _ in range(8):
                token, why = token_for(label, plan, "click")
                if token:
                    break
                log("retry", label=label, do="share", reason=why)
                time.sleep(0.1)
            with open(shared + ".part", "w") as handle:
                handle.write(token or "")
            os.rename(shared + ".part", shared)
        elif step["do"] == "foreign":
            with open(shared) as handle:
                token = handle.read()
            outcome, facts = call(label, "click", {**step["args"], "element_token": token})
            log("foreign", label=label, outcome=outcome, had_token=bool(token),
                reason=facts if isinstance(facts, str) else facts.get("code"))
        elif step["do"] == "keep":
            keep_busy(gen, label, plan, step, shared)
        elif step["do"] == "done":
            open(shared, "w").close()
        else:
            act(gen, label, plan, step)
    finish_turn(gen, "two tasks done " + label)


_other_scenarios = run_scenario


def run_scenario(scenario, tokens, msg, gen):
    if scenario == "twotask":
        scenario_twotask(gen, tokens[1])
    else:
        _other_scenarios(scenario, tokens, msg, gen)

"""
CLAUDE = FAKE_CLAUDE.replace('\nlog("start"', f'\n{TWO_TASK_CLAUDE}\nlog("start"', 1)

# A driver connection that, like the real one, accepts a current token from anyone.
SIMULATED_DRIVER = r"""
import fcntl, json, os, sys, time

# The app gives Claude, and so the driver Claude starts, a short environment with only HOME.
home = os.environ.get("CFFIXED_USER_HOME") or os.environ["HOME"]


def path(name):
    return os.path.join(home, name)


def text(name):
    return open(path(name)).read() if os.path.exists(path(name)) else ""


def put(name, value):
    with open(path(name) + str(os.getpid()), "w") as handle:
        handle.write(value)
    os.rename(path(name) + str(os.getpid()), path(name))


def restarts():
    return text("driver.log").count('["stop"]')


if sys.argv[1:] == ["mcp"]:
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        result = {}
        if message["method"] == "tools/call":
            name, args = message["params"]["name"], message["params"]["arguments"]
            pid = args.get("pid")
            facts, failed = {"status": "ok"}, False
            if name == "bring_to_front":
                time.sleep(0.02)
                put("front", str(pid))
            elif name == "get_window_state":
                snapshot = "s" + os.urandom(4).hex()
                put(f"snapshot_{pid}", f"{snapshot} {restarts()}")
                number = text(f"number_{pid}")
                facts = {"pid": pid, "window_id": args["window_id"], "snapshot_id": snapshot,
                         "elements_complete": True, "elements": [
                    {"element_token": f"{snapshot}:{i}", "role": role, "label": label,
                     "actions": ["AXPress"], "enabled": True}
                    for i, (role, label) in enumerate([
                        ("AXButton", f"Fixture {number} x"),
                        ("AXTextField", f"Note Fixture {number} x")])]}
            elif name in ("click", "type_text"):
                current = f'{args["element_token"].split(":")[0]} {restarts()}'
                owner = next((p for p in text("pids").split()
                              if text(f"snapshot_{p}") == current), None)
                if owner is None or owner != str(pid):
                    facts, failed = {"status": "refused", "code": "stale_element_token"}, True
                else:
                    with open(path("effects"), "a") as handle:
                        fcntl.flock(handle, fcntl.LOCK_EX)
                        handle.write(json.dumps([owner, name, args.get("text", "")]) + "\n")
                    # Over 0.4 s: a quicker change of app is never taken for the owner's.
                    time.sleep(0.45)
            result = {"content": [{"type": "text", "text": json.dumps(facts)}],
                      "structuredContent": facts, "isError": failed}
            if args.get("include_screenshot"):
                result["content"].append({"type": "image", "data": "", "mimeType": "image/png"})
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
    sys.exit(0)
"""


class Window(NamedTuple):
    number: int
    pid: int
    window_id: int
    look: Callable[[], tuple[int, str]]  # clicks and field text, from the window itself
    texts: list[str]  # every field text seen, because typing may replace what was there
    say: Callable[[str], object] = lambda text: None  # shows the owner an instruction

    def sample(self) -> int:
        clicks, text = self.look()
        if text not in self.texts:
            self.texts.append(text)
        return clicks


def _plan(
    agent: Agent, label: str, window: Window, steps: list[dict[str, Any]], screenshots: bool
) -> None:
    plan = {
        "number": window.number,
        "pid": window.pid,
        "window_id": window.window_id,
        "steps": steps,
        "screenshots": screenshots,
    }
    (agent.home / f"plan_{label}.json").write_text(json.dumps(plan))


def _rounds(label: str, count: int) -> list[dict[str, Any]]:
    return [
        step
        for n in range(count)
        for step in ({"do": "click"}, {"do": "type", "text": f"<{label}{n}>"})
    ]


def _settle(agent: Agent, keys: str, windows: dict[str, Window]) -> dict[str, Any]:
    """Wait until the named tasks ended or paused, and nothing waits for the driver."""

    def ended() -> dict[str, Any] | None:
        for window in windows.values():
            window.sample()
        state = agent.send("twoTaskState")
        over = all(state[k]["phase"] != "running" or state[k]["paused"] for k in keys)
        return state if over and state["A"]["driver_reset_active"] is False else None

    return dict(_wait(ended, f"tasks {keys} to end", timeout=45, interval=0.05))


def _judge(agent: Agent, label: str, window: Window, before: int) -> Any:
    """Compare what one task sent with what its window counted."""
    acts = [e for e in agent.events("act") if e["label"] == label]
    sent = Counter((e["do"], e["outcome"]) for e in acts)
    clicks = window.sample() - before
    for event in acts:
        if event["do"] == "type":
            copies = max(text.count(event["text"]) for text in window.texts)
            fewest = 1 if event["outcome"] == "accepted" else 0
            assert fewest <= copies <= 1, (label, event, window.texts)
    # A click whose answer never came may or may not have landed, but only once.
    started = [e for e in agent.events("sent") if e["label"] == label and e["tool"] == "click"]
    assert sent["click", "accepted"] <= clicks <= len(started), (label, sent, clicks)
    return {
        "clicks": clicks,
        "acts": {f"{do} {outcome}": n for (do, outcome), n in sent.items()},
        "retries": Counter(e["reason"][:80] for e in agent.events("retry") if e["label"] == label),
    }


def run_two_tasks(
    agent: Agent, one: Window, two: Window, report: dict[str, Any], screenshots: bool = False
) -> None:
    agent.send("cu20Prepare")
    _wait(lambda: len(agent.events("initialized")) >= 2, "both tasks to be ready")

    def part(name: str, steps: dict[str, list[dict[str, Any]]], stop_a: bool = False) -> None:
        row = report[name] = {}
        windows = {"A": one, "B": two}
        before = {key: windows[key].sample() for key in "AB"}
        for key, plan in steps.items():
            _plan(agent, name + key, windows[key], plan, screenshots and key == "B")
        started = time.monotonic()
        for key in steps:
            agent.send("cu20Run", key=key, text=f"twotask {name}{key}")
        if stop_a:
            _wait(
                lambda: agent.send("cu20State")["A"]["has_acting_in_flight"],
                "task A to act",
                interval=0.002,
            )
            agent.send("cu20Stop", key="A")
        state = _settle(agent, "".join(steps), windows)
        row["seconds"] = round(time.monotonic() - started, 1)
        time.sleep(0.5)  # An action sent just before a stop may still land.
        row["input_seen"] = state["input_seen"]
        for key in "AB":
            row[key] = {
                "phase": state[key]["phase"],
                "paused": state[key]["paused"] and (state[key]["pause_reason"] or True),
                **_judge(agent, name + key, windows[key], before[key]),
            }
            assert not state[key]["paused"], (name, key, row)
            expected = "stopped" if stop_a and key == "A" else "done"
            assert key not in steps or row[key]["phase"] == expected, (name, key, row)
            gave_up = [e for e in agent.events("act") if e["outcome"] in ("given up", "refused")]
            assert not gave_up, gave_up
            # Every planned step was done. Only a driver restart may hide an answer.
            if key in steps and expected == "done":
                planned = Counter(s["do"] for s in steps[key] if s["do"] in ("click", "type"))
                acts = [e for e in agent.events("act") if e["label"] == name + key]
                assert Counter(e["do"] for e in acts) == planned, (name, key, row)
                assert stop_a or all(e["outcome"] == "accepted" for e in acts), (name, key, row)
        # Every action went to the window of the task that sent it.
        for event in agent.events("sent"):
            owner = windows[event["label"][-1]]
            args = event["arguments"]
            assert (args["pid"], args["window_id"]) == (owner.pid, owner.window_id), event

    part("together", {"A": _rounds("a", 2), "B": _rounds("b", 2)})

    there, here = ({"pid": w.pid, "window_id": w.window_id, "file": "token"} for w in (one, two))
    part(
        "foreign",
        {
            "A": [{"do": "share", "file": "token"}, {"do": "wait", "file": "tried"}],
            "B": [
                {"do": "wait", "file": "token"},
                *(
                    {
                        "do": "foreign",
                        "file": "token",
                        "args": {k: w[k] for k in ("pid", "window_id")},
                    }
                    for w in (there, here)
                ),
                {"do": "done", "file": "tried"},
            ],
        },
    )
    tries = agent.events("foreign")
    report["foreign"]["tries"] = [(e["outcome"], e["reason"]) for e in tries]
    assert [(e["outcome"], e["had_token"]) for e in tries] == [("denied", True)] * 2, tries

    part("stop", {"A": [{"do": "click"}] * 8, "B": _rounds("c", 2)}, stop_a=True)
    state = agent.send("cu20State")
    report["stop"]["driver_restarts"] = state["A"]["driver_reset_generation"]
    assert state["A"]["driver_ready"] and state["A"]["driver_reset_generation"] == 1
    part("after", {"A": _rounds("d", 1)})


# What the owner does, in whose window, what they are asked, and whether the other task acts too.
# A key goes to the window in front, so the other task only reads during that step.
OWN_INPUT: tuple[tuple[str, str, str, bool], ...] = (
    ("click", "A", "Please CLICK ONCE on this text", True),
    ("scroll", "B", "Please SCROLL over this text", True),
    ("key", "A", "Don't click. Just press the letter A once", False),
)


def _running(agent: Agent) -> bool:
    state = agent.send("cu20State")
    return any(state[key]["phase"] == "running" for key in "AB")


def run_own_input(
    agent: Agent,
    windows: dict[str, Window],
    report: dict[str, Any],
    owner: Callable[[str, Window], object] = lambda kind, window: None,
    patience: float = 60,
    rest: float = 1.0,
) -> None:
    """The owner uses one task's window: that task pauses, the other goes on.

    Only a pause caused by the asked input counts. After any other input the step is repeated.
    """
    agent.send("cu20Prepare")
    _wait(lambda: len(agent.events("initialized")) >= 2, "both tasks to be ready")

    def done(label: str) -> int:
        return sum(
            e["label"] == label and e["outcome"] in ("accepted", "read")
            for e in agent.events("busy")
        )

    def part(name: str, kind: str, used: str, text: str, both_act: bool) -> bool:
        other = "B" if used == "A" else "A"
        row = report[name] = {}
        over = f"over_{name}"
        before = len(agent.send("twoTaskState")["owner_input"])
        for window in windows.values():
            window.say("Please wait, hands off")
        for key, window in windows.items():
            step = {"do": "keep", "file": over, "act": both_act or key == used, "rest": rest}
            _plan(agent, name + key, window, [step], False)
            agent.send("cu20Run", key=key, text=f"twotask {name}{key}")

        def paused() -> dict[str, Any] | None:
            now = agent.send("twoTaskState")
            return now if now["A"]["paused"] or now["B"]["paused"] else None

        def again() -> bool:
            (agent.home / over).touch()
            for key in "AB":
                agent.send("cu20Stop", key=key)
            _wait(lambda: not _running(agent), "both tasks to stop", timeout=20)
            return False

        _wait(
            lambda: paused() or min(done(name + k) for k in "AB") >= 2,
            "both tasks to work",
            timeout=45,
        )
        state = agent.send("twoTaskState")
        early = state["owner_input"][before:]
        if paused():
            row["too_early"] = [(e["kind"], e["window"]) for e in early[:12]]
            assert any(e["window"] != "elsewhere" for e in early), (name, "paused by itself", row)
            return again()
        before += len(early)

        windows[used].say(text)
        owner(kind, windows[used])

        try:
            state = dict(_wait(paused, f"CU2 to notice the {kind}", timeout=patience))
            time.sleep(0.1)  # The watcher notes an input just after the app was told of it.
        finally:
            inputs = agent.send("twoTaskState")["owner_input"][before:]
            row["owner_input"] = [
                (e["kind"], e["window"], round(e["at"], 2), e["under_driver"]) for e in inputs[:12]
            ]
        windows[used].say("Thank you. Please wait, hands off")
        row["reason"] = state[used]["owner_pause_code"]
        row["other_paused"] = state[other]["paused"]
        cause = next((e for e in inputs if e["window"] != "elsewhere"), None)
        assert cause is not None, (name, row)
        row["cause"] = (cause["kind"], cause["window"])
        row["paused_within_s"] = round(state["now"] - cause["at"], 2)
        # The very first input in a task's window has to pause that task, and only that one.
        assert row["paused_within_s"] < 1, (name, row)
        hit, missed = (used, other) if cause["window"] == used else (other, used)
        assert state[hit]["paused"] and not state[missed]["paused"], (name, row)
        assert state[hit]["owner_pause_code"] == "owner_window_hit", (name, row)
        if (cause["kind"], cause["window"]) != (kind, used):
            return again()

        time.sleep(1.5)  # An action sent just before the pause may still land.
        clicks, more = windows[used].look()[0], done(name + other)
        _wait(lambda: done(name + other) >= more + 2, "the other task to go on", timeout=20)
        row["other_went_on"] = done(name + other) - more
        row["clicks_while_paused"] = windows[used].look()[0] - clicks
        assert row["clicks_while_paused"] == 0, (name, row)
        state = agent.send("twoTaskState")
        assert state[used]["paused"] and not state[other]["paused"], (name, row)

        (agent.home / over).touch()
        _wait(
            lambda: agent.send("cu20State")[other]["phase"] == "done",
            "the other task to end",
            timeout=20,
        )
        agent.send("cu20Stop", key=used)
        _wait(lambda: agent.send("cu20State")[used]["phase"] != "running", "the paused task to end")
        return True

    for kind, used, text, both_act in OWN_INPUT:
        tries = (part(f"{kind}{n}", kind, used, text, both_act) for n in (1, 2, 3))
        assert any(tries), f"another input came before the {kind} three times"
    for window in windows.values():
        window.say("Done. Thank you!")


@contextmanager
def rehearsal(
    harness_binary: Path,  # noqa: F811
    root: Path,
) -> Iterator[tuple[Agent, Window, Window]]:
    """Two tasks with a simulated driver, and two windows that exist only on paper."""
    agent = Agent(harness_binary, root, DESKAGENT_DISABLE_PERFORMANCE="scene,spare")
    sleepers = [subprocess.Popen(["/bin/sleep", "120"]) for _ in "AB"]
    try:
        _script(agent.home / ".local" / "bin" / "claude", CLAUDE)
        _script(agent.driver, SIMULATED_DRIVER + FAKE_DRIVER)
        (agent.home / "pids").write_text(" ".join(str(p.pid) for p in sleepers))
        (agent.home / "front").write_text("1")

        def window(number: int, pid: int) -> Window:
            (agent.home / f"number_{pid}").write_text(str(number))

            def look() -> tuple[int, str]:
                path = agent.home / "effects"
                lines = path.read_text().splitlines() if path.exists() else []
                mine = [e for e in map(json.loads, lines) if e[0] == str(pid)]
                typed = "".join(e[2] for e in mine)
                return sum(e[1] == "click" for e in mine), typed

            return Window(number, pid, number * 10 + 1, look, [])

        one, two = (window(n, p.pid) for n, p in enumerate(sleepers, 1))
        pairs = [[w.pid, w.window_id] for w in (one, two)]
        assert agent.send("twoTaskSetup", dir=str(root / "logs"), windows=pairs)["ok"]
        yield agent, one, two
    finally:
        agent.close()
        for sleeper in sleepers:
            sleeper.kill()
            sleeper.wait()


@contextmanager
def real_desktop(
    harness_binary: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    report: dict[str, Any],
) -> Iterator[tuple[Agent, Window, Window]]:
    """Two tasks with the real driver in two disposable windows. Prints the report."""
    from bench.driver_probe import driver, fixture, use_built_fixture

    from deskagent.drivers.desktop import load_desktop_profile, verify_cua_installation
    from deskagent.runtime.lease import acquire_session_lock

    monkeypatch.setenv("DESKAGENT_APPKIT_FIXTURE", "")  # restores it afterwards
    use_built_fixture()
    pin = load_desktop_profile().manifest.macos
    assert pin is not None
    try:
        with ExitStack() as stack:
            stack.enter_context(acquire_session_lock(owner="cu04"))
            installed = verify_cua_installation(pin)
            # Short, because the driver's socket path has a length limit.
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp")))
            agent = Agent(
                harness_binary,
                root,
                driver_app=Path(pin.app_path),
                DESKAGENT_DISABLE_PERFORMANCE="scene,spare",
            )
            stack.callback(driver, installed.cli_path, agent.home, "stop")
            stack.callback(agent.close)
            _script(agent.home / ".local" / "bin" / "claude", CLAUDE)
            settings = agent.home / ".cua-driver"
            settings.mkdir()
            (settings / "config.json").write_text('{"telemetry_enabled": false}\n')

            def window(number: int) -> Window:
                probe = fixture(stack, root, number, {}, steady=False)
                seen = probe()

                def look() -> tuple[int, str]:
                    now = probe(True)
                    return now.clicks, now.note

                return Window(
                    number, seen.pid, seen.window, look, [], lambda text: probe(True, text)
                )

            one, two = window(1), window(2)
            pairs = [[w.pid, w.window_id] for w in (one, two)]
            setup = agent.send("twoTaskSetup", dir=str(root / "logs"), live=True, windows=pairs)
            assert setup["listen_access"], "the mouse and key watcher has no access"
            try:
                yield agent, one, two
            finally:
                shown = ("sent", "act", "busy", "retry", "foreign", "hook_reply", "tool_denied")
                report["events"] = [
                    {
                        k: str(v)[:160]
                        for k, v in e.items()
                        if k not in ("event", "pid", "updatedInput")
                    }
                    | {"event": e["event"]}
                    for e in agent.all_events()
                    if e["event"] in shown
                ][-80:]
                last = agent.send("twoTaskState")
                report["input_seen"] = last["input_seen"]
                report["pauses"] = {k: last[k]["owner_pause_code"] for k in "AB"}
                report["retries"] = [
                    (e["label"], e["do"], e["reason"][:300]) for e in agent.events("retry")
                ]
    finally:
        print(json.dumps(report, indent=2))


def _approved(name: str) -> None:
    if {os.environ.get(k) for k in ("DESKAGENT_MAC_LIVE", name)} != {"1"}:
        pytest.skip("needs the owner's yes for this run")


@pytest.mark.macos
def test_two_tasks_rehearsal(harness_binary: Path, tmp_path: Path) -> None:  # noqa: F811
    report: dict[str, Any] = {}
    with rehearsal(harness_binary, tmp_path) as (agent, one, two):
        try:
            # Task B reads with a screenshot, which Claude hands to the app in another shape.
            run_two_tasks(agent, one, two, report, screenshots=True)
        finally:
            print(json.dumps(report, indent=2))


@pytest.mark.macos
def test_own_input_rehearsal(harness_binary: Path, tmp_path: Path) -> None:  # noqa: F811
    report: dict[str, Any] = {}
    clicked_first: list[bool] = []
    with rehearsal(harness_binary, tmp_path) as (agent, one, two):

        def owner(kind: str, window: Window) -> None:
            # Points that only one window covers; the two overlap in the simulated list.
            name, x = ("A", 115) if window is one else ("B", 805)
            if kind == "key" and not clicked_first:
                clicked_first.append(True)  # As in the first live run: the step is repeated.
                kind = "click"
            agent.send("twoTaskOwnerInput", kind=kind, window=name, x=x)

        try:
            run_own_input(agent, {"A": one, "B": two}, report, owner, patience=5, rest=0.1)
            assert set(report) == {"click1", "scroll1", "key1", "key2"}
        finally:
            print(json.dumps(report, indent=2))


@pytest.mark.macos
@pytest.mark.allow_loopback
def test_two_tasks_live(harness_binary: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Opens two test windows, brings them forward in turn, and clicks and types in them."""
    _approved("DESKAGENT_TWO_TASKS_LIVE")
    report: dict[str, Any] = {}
    with real_desktop(harness_binary, monkeypatch, report) as (agent, one, two):
        run_two_tasks(agent, one, two, report)


@pytest.mark.macos
@pytest.mark.allow_loopback
def test_own_input_live(harness_binary: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    """Both tasks work while the owner follows the instructions in the two test windows."""
    _approved("DESKAGENT_OWN_INPUT_LIVE")
    report: dict[str, Any] = {}
    with real_desktop(harness_binary, monkeypatch, report) as (agent, one, two):
        run_own_input(agent, {"A": one, "B": two}, report)
        time.sleep(2)  # Leaves the last message readable.
