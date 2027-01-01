"""CU-04. Read-only two-transport experiment. No production capability switches."""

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
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

from deskagent.drivers.desktop import (
    CuaClient,
    CuaManifest,
    CuaSessionLost,
    HandleStore,
    canonical_digest,
    load_desktop_profile,
    normalize_tool_schema,
    verify_cua_installation,
)
from deskagent.runtime.lease import acquire_session_lock

from .apps.desktop.boundary import default_desktop_config, launch_desktop_fixture

Report = dict[str, Any]
Challenge = tuple[int, int, str]
Target = Callable[[], Challenge]
BLOCKED = "BLOCKED"
PHASES = ("read", "batch", "idle")


class Blocked(Exception):
    """Only fixed diagnostic strings belong in the public report."""


def require(ok: bool, reason: str) -> None:
    if not ok:
        raise Blocked(reason)


def fixture(stack: ExitStack, root: Path, number: int, report: Report) -> Target:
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

    def challenge() -> Challenge:
        nonlocal window
        require(proc.poll() is None, "fixture exited")
        with closing(http.client.HTTPConnection("127.0.0.1", app.port, timeout=2)) as conn:
            conn.request(
                "POST", "/command", b'{"action":"probe","params":{}}', {"X-Session": secret}
            )
            response = conn.getresponse()
            require(response.status == 200, "fixture challenge")
            state = json.loads(response.read(1024))
        if window is None:
            window = state["window"]
        if type(window) is not int or window <= 0 or state["window"] != window:
            raise Blocked("fixture window changed")
        require(state["pid"] == proc.pid and proc.poll() is None, "fixture process changed")
        for sample in ("focus", "pointer"):
            if state[sample] is not True:
                report[sample] = "CHANGED"
                raise Blocked(sample)
        return proc.pid, window, state["label"]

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
        pid, window, label = challenge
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
        return matches[0].element_token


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
    try:
        require(args.live and os.getenv("DESKAGENT_MAC_LIVE") == "1", "opt-in required")
        require(
            sys.platform == "darwin" and os.uname().machine == "arm64", "Apple silicon required"
        )
        pin = manifest.macos
        if pin is None or pin.app_version != "0.55.0":
            raise Blocked("unreviewed version")
        binary = (
            Path(__file__).resolve().parents[1]
            / "build/cu04/Build/Products/Debug/DeskAgentFixture.app/Contents/MacOS/DeskAgentFixture"
        )
        require(binary.is_file() and os.access(binary, os.X_OK), "build the CU-04 fixture")
        os.environ["DESKAGENT_APPKIT_FIXTURE"] = str(binary)
        with ExitStack() as stack:
            stack.enter_context(acquire_session_lock(owner="cu04"))
            installed = verify_cua_installation(pin)
            report["signature"] = installed.as_report()
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp")))
            left, right = (fixture(stack, root, n, report) for n in (1, 2))
            left()
            right()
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

            measure(client, left, right, report)
            sample()
            if len(set(pids)) == 1 and BLOCKED not in pids:
                report["daemon"] = "one shared daemon survived every close"
            left()
            right()
            report["focus"] = report["pointer"] = "unchanged at samples"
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
