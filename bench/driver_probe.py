"""CU-04. Two-transport experiment on two disposable windows. No production capability switches.

Reads only by default. `--input` adds clicks and typing into those two windows.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from deskagent.drivers.desktop import (
    CuaClient,
    CuaManifest,
    CuaSchemaMismatch,
    CuaSessionLost,
    CuaToolResult,
    HandleStore,
    ToolSchemaPin,
    canonical_digest,
    load_desktop_profile,
    normalize_tool_schema,
    verify_cua_installation,
)
from deskagent.runtime.lease import acquire_session_lock

from .apps.desktop.boundary import default_desktop_config, launch_desktop_fixture

Report = dict[str, Any]


class Challenge(NamedTuple):
    """What a fixture window says about itself, independently of the driver."""

    pid: int
    window: int
    label: str
    clicks: int = 0
    note: str = ""


Target = Callable[..., Challenge]
Act = Callable[[], CuaToolResult]
BLOCKED = "BLOCKED"
PHASES = ("read", "batch", "idle")
# Typing comes last, so a field that refuses text cannot hide the other results.
PAIRS = ("click", "close_click", "type", "close_type")
INPUT_PHASES = ("tokens", *PAIRS)
SETTLE_S = 1.0
# The macOS 0.55.0 definitions seen on 2026-12-31. They are accepted in this check only;
# profiles/desktop.json keeps input refused on macOS.
MAC_INPUT_SHA256 = {
    "click": "8b016cede0520aac0f3500b1dbbf8dc99c21ad132b71add768cdaf3a14a637bc",
    "type_text": "d4dbdbe81820efd1a1628a0b174972ecb6e7d99c00a30aa1e1134eacf8140ca6",
}


class Blocked(Exception):
    """Only fixed diagnostic strings belong in the public report."""


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Blocked(reason)


def use_built_fixture() -> None:
    """Launch this checkout's own build, not an older copy beside the fixture's sources."""
    binary = (
        Path(__file__).resolve().parents[1]
        / "build/cu04/Build/Products/Debug/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
    )
    require(binary.is_file() and os.access(binary, os.X_OK), "build the CU-04 fixture")
    os.environ["DESKAGENT_APPKIT_FIXTURE"] = str(binary)


def fixture(
    stack: ExitStack, root: Path, number: int, report: Report, steady: bool = True
) -> Target:
    """One disposable window. `steady` requires an unchanged front app and pointer."""
    path = root / str(number)
    (path / "home").mkdir(parents=True, mode=0o700)
    secret = secrets.token_hex(32)
    ready = path / "ready"
    config = default_desktop_config(
        state_path=path / "state",
        ledger_path=path / "ledger",
        ready_file=ready,
        port_file=path / "port",
        session_secret=secret,
        target_id=number,
        records=[{"id": number, "label": "Fixture"}],
        sibling_records=[],
        fault="session_probe",
    )
    app = launch_desktop_fixture(
        config=config,
        config_path=path / "config",
        private_root=path,
        ready_file=ready,
        log_dir=path,
        ready_timeout_s=5,
    )
    stack.callback(app.teardown)
    (proc,) = app.processes
    require(
        app.backend == "appkit" and json.loads(ready.read_text())["pid"] == proc.pid,
        "fixture identity",
    )
    window: int | None = None

    def challenge(keep: bool = False, banner: str | None = None) -> Challenge:
        nonlocal window
        require(proc.poll() is None, "fixture exited")
        with closing(http.client.HTTPConnection("127.0.0.1", app.port, timeout=2)) as conn:
            params = {"keep": keep} if banner is None else {"keep": keep, "banner": banner}
            body = json.dumps({"action": "probe", "params": params})
            conn.request("POST", "/command", body, {"X-Session": secret})
            response = conn.getresponse()
            require(response.status == 200, "fixture challenge")
            state = json.loads(response.read(4096))
        if window is None:
            window = state["window"]
        if type(window) is not int or window <= 0 or state["window"] != window:
            raise Blocked("fixture window changed")
        require(state["pid"] == proc.pid and proc.poll() is None, "fixture process changed")
        for sample in ("focus", "pointer"):
            if steady and state[sample] is not True:
                report[sample] = "CHANGED"
                raise Blocked(sample)
        return Challenge(proc.pid, window, state["label"], state["clicks"], state["note"])

    return challenge


class ProbeClient(CuaClient):
    """Observe the existing transport after flush. Never extend its tool allowlist."""

    def __init__(self, manifest: CuaManifest, executable: str, root: Path, row: Report):
        super().__init__(
            manifest, executable=executable, temp_root=root, default_timeout_s=3, start_timeout_s=4
        )
        self.row = row
        self.shared_home = root / "home"
        self.handles = HandleStore(self.session_label)
        self.sent = threading.Event()
        self.calls = 0
        self.trigger = 1
        self.server_ids: set[str | None] = set()
        self.snapshots: set[str] = set()
        self.verified = 0

    def _create_private_session(self) -> tuple[Path, dict[str, str]]:
        """Like the app, every proxy uses one daemon, which the driver finds through HOME."""
        session_dir, env = super()._create_private_session()
        config = self.shared_home / ".cua-driver"
        config.mkdir(parents=True, mode=0o700, exist_ok=True)
        (config / "config.json").write_text('{"telemetry_enabled": false}\n')
        return session_dir, {**env, "HOME": str(self.shared_home)}

    def _verify_and_pin_tools(self, tools: Sequence[Any]) -> None:
        self.row["observed_schema_sha256"] = {
            entry["name"]: canonical_digest(normalize_tool_schema(entry["inputSchema"]))
            for entry in tools
            if entry["name"] in (*self.manifest.allowed_tools, "run_steps")
        }
        super()._verify_and_pin_tools(tools)
        self.row["matched"] = sorted(self.active_tools)

    def _send_raw(self, payload: Mapping[str, Any]) -> None:
        super()._send_raw(payload)
        if payload.get("method") == "tools/call":
            self.calls += 1
            if self.calls == self.trigger:
                self.sent.set()

    def pending(self) -> bool:
        with self._state_lock:
            return not self.dead and any(q.empty() for q in self._pending.values())

    def read(self, challenge: Challenge) -> str:
        pid, window, label = challenge[:3]
        result = self.get_window_state(
            pid=pid,
            window_id=window,
            include_screenshot=False,
            include_accessibility_tree=True,
            max_image_dimension=None,
            timeout_ms=1500,
        )
        data = result.structured
        require(result.ok and not result.images, "AX read")
        # Key names and counts only, to compare the reply's shape with what CU2 expects.
        listed = data.get("elements")
        rows = [e for e in listed if isinstance(e, dict)] if isinstance(listed, list) else []
        mine = [e for e in rows if label in (e.get("label"), e.get("description"))]
        self.row["reply"] = {
            "keys": sorted(data),
            "elements": len(rows),
            "challenge_controls": len(mine),
            "control_keys": sorted({key for e in mine for key in e}),
            "control_actions": sorted({str(a) for e in mine for a in e.get("actions") or ()}),
        }
        require(
            data.get("window_id") == window
            and ("pid" not in data or data["pid"] == pid)
            and data.get("window_title") == "Records — DeskAgent Fixture",
            "wrong target",
        )
        if "session" in data:
            require(data["session"] == self.session_label, "label mismatch")
        server_id = data.get("session_id")
        self.server_ids.add(server_id if isinstance(server_id, str) and server_id else None)
        require(len(self.server_ids - {None}) <= 1, "changed session ID")
        elements = data["elements"]
        snapshot_id = data["snapshot_id"]
        require(
            isinstance(snapshot_id, str)
            and bool(snapshot_id)
            and snapshot_id not in self.snapshots,
            "stale snapshot",
        )
        self.snapshots.add(snapshot_id)
        # The macOS build reports window bounds only together with a screenshot.
        bounds = data.get("window_bounds") or {"width": 1, "height": 1}
        snapshot = self.handles.issue_snapshot(
            pid=pid,
            window_id=window,
            snapshot_id=snapshot_id,
            elements=elements,
            total_elements=len(elements),
            truncated=data.get("truncated") is True,
            title=data["window_title"],
            capture_id=None,
            window_width=bounds["width"],
            window_height=bounds["height"],
            driver_width=0,
            driver_height=0,
            scale=0,
            coordinate_frame="unknown",
            screenshot_frame_valid=False,
        )
        matches = [h for h in snapshot.handles if label in (h.label, h.description)]
        require(len(matches) == 1, "missing or ambiguous challenge handle")
        self.verified += 1
        # Taken from the raw rows: CU2's own handles leave out controls without a known action.
        self.notes = [
            e
            for e in rows
            if f"Note {label}" in (e.get("label"), e.get("title"), e.get("description"))
        ]
        return matches[0].element_token


class InputClient(ProbeClient):
    """Adds background clicks and typing by element token, into the given windows only."""

    def __init__(
        self,
        manifest: CuaManifest,
        executable: str,
        root: Path,
        row: Report,
        windows: frozenset[tuple[int, int]],
        pins: Mapping[str, str] = MAC_INPUT_SHA256,
    ):
        super().__init__(manifest, executable, root, row)
        self.windows = windows
        self.pins = pins

    def _verify_and_pin_tools(self, tools: Sequence[Any]) -> None:
        """Verify the reading tools as usual, then accept input by its exact definition hash."""
        super()._verify_and_pin_tools(tools)
        schemas = dict(self.manifest.tool_schemas)
        for name, digest in self.pins.items():
            found = [normalize_tool_schema(t["inputSchema"]) for t in tools if t["name"] == name]
            if len(found) != 1 or canonical_digest(found[0]) != digest:
                raise CuaSchemaMismatch(f"CUA tool schema for {name} is not the one reviewed")
            (schema,) = found
            names = tuple(sorted(schema["properties"]))
            schemas[name] = ToolSchemaPin(name, schema, digest, names, tuple(schema["required"]))
            self._validators[name] = Draft202012Validator(schema)
        allowed = (*self.manifest.allowed_tools, *self.pins)
        self.manifest = replace(self.manifest, allowed_tools=allowed, tool_schemas=schemas)
        self._active_tools = self._active_tools | frozenset(self.pins)
        self.row["matched"] = sorted(self.active_tools)

    def _send_raw(self, payload: Mapping[str, Any]) -> None:
        if payload.get("method") == "tools/call":
            tool, sent = payload["params"]["name"], payload["params"]["arguments"]
            require((sent["pid"], sent["window_id"]) in self.windows, "foreign window")
            if tool != "get_window_state":
                keys = {"pid", "window_id", "session", "delivery_mode", "element_token"}
                require(
                    set(sent) == (keys if tool == "click" else keys | {"text"})
                    and tool in self.pins
                    and sent["delivery_mode"] == "background",
                    "unscoped input",
                )
        super()._send_raw(payload)

    def field(self) -> str:
        """The text field's token from the latest read."""
        require(len(self.notes) == 1, "missing or ambiguous text field")
        (note,) = self.notes
        self.row["text_field"] = {"role": note.get("role"), "actions": note.get("actions")}
        return str(note["element_token"])

    def press(self, where: Challenge, token: str) -> Act:
        return lambda: self.click(pid=where.pid, window_id=where.window, element_token=token)

    def write(self, where: Challenge, token: str, text: str) -> Act:
        return lambda: self.type_text(
            pid=where.pid, window_id=where.window, text=text, element_token=token
        )


def cancel(pool: ThreadPoolExecutor, a: ProbeClient, target: Target, phase: str) -> str:
    if phase == "idle":
        require(not a.pending() and not a.dead, "A unavailable before idle close")
        a.close()
        return "closed"

    # A local batch has a verified prefix, one pending read and a reserved tail.
    count = 3 if phase == "batch" else 1
    a.trigger = a.calls + (2 if phase == "batch" else 1)
    a.sent.clear()

    def run() -> None:
        for _ in range(count):
            a.read(target())

    task = pool.submit(run)
    sent = a.sent.wait(3)
    pending = sent and a.pending()
    a.close()
    try:
        task.result(timeout=4)
    except CuaSessionLost:
        if pending and a.calls == a.trigger == a.verified + 1:
            return "interrupted"
    return BLOCKED


def measure(
    client: Callable[[Report], ProbeClient], left: Target, right: Target, report: Report
) -> None:
    rows = report["transports"] = {"B": {}}
    b = client(rows["B"])
    with ThreadPoolExecutor(max_workers=2) as pool, b:
        for phase in PHASES:
            row = report[phase]
            a = client(rows.setdefault("A_" + phase, {}))
            with a:
                require(
                    a.session_label != b.session_label
                    and a._process is not None
                    and b._process is not None
                    and a._process.pid != b._process.pid,
                    "shared transport",
                )
                x, y = left(), right()
                require(x[0] != y[0] and x[1] != y[1] and x[2] != y[2], "shared fixture")
                b.trigger = b.calls + 1
                b.sent.clear()
                first, second = pool.submit(a.read, x), pool.submit(b.read, y)
                both = a.sent.wait(3) and b.sent.wait(3) and a.pending() and b.pending()
                token, control = first.result(), second.result()
                row["targeting"] = "verified"
                row["overlap"] = "both pending" if both else BLOCKED
                row["sessions"] = "distinct transports and labels"
                require(a.handles.handle_for_token(token) is not None, "missing original handle")
                proxy = a._process
                print(f"A close trial ({phase})", file=sys.stderr, flush=True)
                outcome = cancel(pool, a, left, phase)
                require(proxy is not None and proxy.poll() is not None, "A proxy still running")
                row["cancel"] = outcome
                a.handles.invalidate_all()
                before = b.calls
                require(
                    a.handles.handle_for_token(token) is None
                    and b.handles.handle_for_token(control) is not None
                    and b.handles.handle_for_token(token) is None
                    and b.calls == before,
                    "stale token isolation",
                )
                row["stale"] = "refused locally"
                b.read(right())
                row["survival"] = "fresh B challenge"
                print("B verified after close", file=sys.stderr, flush=True)
                require(a.snapshots.isdisjoint(b.snapshots), "shared snapshot ID")
                row["snapshots"] = "distinct IDs"
                require(not ((a.server_ids & b.server_ids) - {None}), "shared session ID")
                if None not in a.server_ids | b.server_ids:
                    row["session_ids"] = "distinct reported IDs"


def answer(act: Act) -> str:
    """The driver's own word on an action. The fixture decides what really happened."""
    try:
        result = act()
    except CuaSessionLost:
        return "unknown"
    code = result.refusal_code or result.error_code or result.effect or "unspecified"
    code = code if re.fullmatch(r"[a-z_]{1,48}", code) else "other"
    return f"{'accepted' if result.ok else 'refused'}: {code}"


def effect(old: Challenge, new: Challenge, text: str | None) -> str:
    """Compare one window before and after one click (text is None) or one typed text."""
    clicks = new.clicks - old.clicks
    if clicks == 0 and new.note == old.note:
        return "none"
    if text is None and clicks == 1 and new.note == old.note:
        return "once"
    if text is not None and clicks == 0 and new.note in (old.note + text, text + old.note, text):
        return "once"
    raise Blocked("wrong, partial or repeated input")


def measure_input(
    client: Callable[[Report], InputClient], left: Target, right: Target, report: Report
) -> None:
    rows = report["transports"] = {"B": {}}

    def settled() -> tuple[Challenge, Challenge]:
        time.sleep(SETTLE_S)
        return left(True), right(True)

    def phase(name: str) -> tuple[Report, InputClient]:
        print(f"{name} trial", file=sys.stderr, flush=True)
        return report[name], client(rows.setdefault("A_" + name, {}))

    b = client(rows["B"])
    with ThreadPoolExecutor(max_workers=2) as pool, b:
        row, a = phase("tokens")
        with a:
            stale = a.read(left())
            x, y = left(), right()
            token = a.read(x)
            before = (x, y)
            for trial, act in (
                ("stale", a.press(x, stale)),
                ("other_window", b.press(y, token)),
                ("other_session", b.press(x, token)),
            ):
                row[trial] = answer(act)
                after = settled()
                row[trial + "_effect"] = [
                    effect(o, n, None) for o, n in zip(before, after, strict=True)
                ]
                before = after
        for name in PAIRS:
            row, a = phase(name)
            closing_a, typing = name.startswith("close"), name.endswith("type")
            with a:
                x, y = left(), right()
                require(x.pid != y.pid and x.window != y.window, "shared fixture")
                press_a, press_b = a.read(x), b.read(y)
                text_a, text_b = (secrets.token_hex(4) if typing else None for _ in "ab")
                act_a = a.write(x, a.field(), text_a) if text_a else a.press(x, press_a)
                act_b = b.write(y, b.field(), text_b) if text_b else b.press(y, press_b)
                for c in (a, b):
                    c.trigger = c.calls + 1
                    c.sent.clear()
                first, second = pool.submit(answer, act_a), pool.submit(answer, act_b)
                both = a.sent.wait(3) and b.sent.wait(3) and a.pending() and b.pending()
                row["overlap"] = "both pending" if both else BLOCKED
                if closing_a:
                    a.close()
                row["a_answer"], row["b_answer"] = first.result(), second.result()
                after = settled()
                # Nothing is ever sent again: an unknown outcome is only looked up.
                row["a_effect"] = effect(x, after[0], text_a)
                row["b_effect"] = effect(y, after[1], text_b)
                if closing_a:
                    row["closed_token"] = answer(b.press(x, press_a))
                    last = settled()
                    row["closed_token_effect"] = effect(after[0], last[0], None)
                    require(effect(after[1], last[1], None) == "none", "token crossed windows")


def input_proven(report: Report) -> bool:
    """Each window got its own input once, and closing A neither stopped nor repeated B's."""
    rows = [report[name] for name in PAIRS]
    return (
        all(row["b_effect"] == "once" and row["overlap"] != BLOCKED for row in rows)
        and all(report[name]["a_effect"] == "once" for name in ("click", "type"))
        and all(report[name]["a_answer"] == "unknown" for name in ("close_click", "close_type"))
        and report["tokens"]["stale"].startswith("refused")
        and report["tokens"]["stale_effect"] == ["none", "none"]
    )


def driver(cli: str, home: Path, command: str) -> str:
    done = subprocess.run(
        [cli, command],
        env={"PATH": "/usr/bin:/bin", "HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return done.stdout + done.stderr


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--input", action="store_true", help="click and type in the two windows")
    args = parser.parse_args()
    manifest = load_desktop_profile().manifest.for_host()
    report: Report = {
        "version": manifest.version,
        "expected_tools_digest": manifest.tools_digest,
        "enabled": [],
        "status": BLOCKED,
        "signature": BLOCKED,
        "focus": BLOCKED,
        "pointer": BLOCKED,
        "cursor_visibility": BLOCKED,
        "daemon": BLOCKED,
        "daemon_isolation": BLOCKED,
        "native_batch": "unsupported by CU2",
        "writes": BLOCKED,
    }
    identity = ("sessions", "session_ids", "snapshots")
    checks = (*identity, "targeting", "overlap", "cancel", "survival", "stale")
    for phase in PHASES:
        report[phase] = dict.fromkeys(checks, BLOCKED)
    if args.input:
        for phase in PHASES:
            del report[phase]
        report.update({name: {} for name in INPUT_PHASES})
    try:
        require(args.live and os.getenv("DESKAGENT_MAC_LIVE") == "1", "opt-in required")
        require(
            sys.platform == "darwin" and os.uname().machine == "arm64", "Apple silicon required"
        )
        pin = manifest.macos
        if pin is None or pin.app_version != "0.55.0":
            raise Blocked("unreviewed version")
        use_built_fixture()
        with ExitStack() as stack:
            stack.enter_context(acquire_session_lock(owner="cu04"))
            installed = verify_cua_installation(pin)
            report["signature"] = installed.as_report()
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp")))
            left, right = (fixture(stack, root, n, report) for n in (1, 2))
            windows = frozenset(target()[:2] for target in (left, right))
            stack.callback(driver, installed.cli_path, root / "home", "stop")
            pids: list[str] = []

            def sample() -> None:
                found = re.search(
                    r"pid\D{0,3}(\d+)", driver(installed.cli_path, root / "home", "status")
                )
                pids.append(found[1] if found else BLOCKED)

            def client(row: Report) -> ProbeClient:
                if row is not report["transports"]["B"]:
                    sample()
                return ProbeClient(manifest, installed.cli_path, root, row)

            def input_client(row: Report) -> InputClient:
                if row is not report["transports"]["B"]:
                    sample()
                return InputClient(manifest, installed.cli_path, root, row, windows)

            if args.input:
                measure_input(input_client, left, right, report)
            else:
                measure(client, left, right, report)
            sample()
            if len(set(pids)) == 1 and BLOCKED not in pids:
                report["daemon"] = "one shared daemon survived every close"
            left()
            right()
            report["focus"] = report["pointer"] = "unchanged at samples"
        if args.input:
            require(input_proven(report), "input not proven")
            report["writes"] = "each window changed once"
        else:
            require(all(report[p]["cancel"] != BLOCKED for p in PHASES), "missed cancellation")
        report["status"] = "observations collected"
    except Blocked as exc:
        report["reason"] = str(exc)
    except Exception as exc:
        report["reason"] = type(exc).__name__
        if isinstance(exc, KeyError):
            report["missing_key"] = str(exc.args[0])
    print(json.dumps(report, indent=2, sort_keys=True))
    return 2 if report["status"] == BLOCKED else 0


if __name__ == "__main__":
    raise SystemExit(main())
