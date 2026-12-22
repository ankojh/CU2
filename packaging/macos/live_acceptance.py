#!/usr/bin/env python3
"""Opt-in live acceptance runner for ticket 09 on Apple silicon macOS 14+.

Run from the repository root with:

    DESKAGENT_MAC_LIVE=1 DESKAGENT_MAC_DESKAGENT_APP=/path/DeskAgent.app \\
    DESKAGENT_MAC_FIXTURE_APP=/path/DeskAgentFixture.app \\
    .venv/bin/python packaging/macos/live_acceptance.py [--only STEP]

Steps:
  bridge       bundled Swift host Process launch: nonce handshake, task ack,
               priority stop pipe, and closed-descriptor negative failure;
  cua-fixture  real signed CuaDriver get_window_state on the AppKit fixture
               and a verified semantic click mutation persisted to the ledger;
  retina       Retina 2x snapshot metadata, exact pixel/point mapping and a
               verified coordinate click on the fixture's known record target;
  focus        host WindowProbe unique foreground match and duplicate-window
               ambiguity rejection.

Exit codes: 0 all requested steps passed, 2 a concrete prerequisite is
BLOCKED, 1 a runnable check failed.  This runner never reports a skip as a
pass and never uses credentials, paid calls or the network.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import platform
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

STEP_NAMES = ("bridge", "cua-fixture", "retina", "focus")


def _blocked(detail: str) -> dict[str, Any]:
    return {"status": "blocked", "detail": detail}


def _failed(detail: str) -> dict[str, Any]:
    return {"status": "failed", "detail": detail}


def _passed(detail: str) -> dict[str, Any]:
    return {"status": "passed", "detail": detail}


def _find_app(env_name: str, relative_candidates: list[str], executable: str) -> Path | None:
    candidates: list[Path] = []
    override = os.environ.get(env_name)
    if override:
        candidates.append(Path(override))
    candidates.extend(REPO_ROOT / item for item in relative_candidates)
    for candidate in candidates:
        if candidate.is_dir() and (candidate / "Contents" / "MacOS" / executable).is_file():
            return candidate
        if candidate.is_file() and candidate.name == executable:
            return candidate.parent.parent.parent
    return None


def _host_app() -> Path | None:
    return _find_app(
        "DESKAGENT_MAC_DESKAGENT_APP",
        [
            "build/macos/DeskAgent.app",
            "build/macos/products/DeskAgent.app",
            "build/ci-derived/Build/Products/Debug/DeskAgent.app",
            "build/ci-derived/Build/Products/Release/DeskAgent.app",
        ],
        "DeskAgent",
    )


def _fixture_app() -> Path | None:
    return _find_app(
        "DESKAGENT_MAC_FIXTURE_APP",
        [
            "build/macos/DeskAgentFixture.app",
            "build/macos/products/DeskAgentFixture.app",
            "build/ci-fixture-derived/Build/Products/Debug/DeskAgentFixture.app",
            "build/ci-fixture-derived/Build/Products/Release/DeskAgentFixture.app",
            "mac/Fixture/DeskAgentFixture.app",
        ],
        "DeskAgentFixture",
    )


def _platform_blocked() -> str | None:
    if platform.system() != "Darwin":
        return "real Apple silicon macOS 14+ host is unavailable on this machine"
    if platform.machine() != "arm64":
        return "Apple silicon arm64 hardware is required (Intel is out of scope)"
    version = platform.mac_ver()[0] or "0"
    try:
        major = int(version.split(".", 1)[0])
    except ValueError:
        major = 0
    if major < 14:
        return f"macOS 14 or newer is required (found {version})"
    if os.environ.get("DESKAGENT_MAC_LIVE") != "1":
        return "opt-in live acceptance requires DESKAGENT_MAC_LIVE=1"
    return None


def _sanitized_env(home: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": home,
        "TMPDIR": home,
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
    }
    for key in (
        "DESKAGENT_SELFTEST_PYTHON",
        "DESKAGENT_SELFTEST_WORKER",
        "DESKAGENT_SELFTEST_SITE",
    ):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if extra:
        env.update(extra)
    return env


def _run_host_probe(host_executable: Path, temp: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        result = subprocess.run(
            [str(host_executable), "--probe-selftest"],
            cwd=str(REPO_ROOT),
            env=_sanitized_env(temp),
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"host probe failed to run: {type(exc).__name__}"
    if result.returncode != 0:
        return None, f"host probe exited {result.returncode}"
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        return None, "host probe produced no report (no logged-in WindowServer session)"
    try:
        report = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None, "host probe returned malformed JSON"
    if not isinstance(report, dict):
        return None, "host probe report is not an object"
    return report, None


def _preflight_probe(report: dict[str, Any]) -> str | None:
    session = report.get("session")
    if not isinstance(session, dict) or not isinstance(session.get("session"), dict):
        return "host probe session metadata missing"
    state = session["session"]
    if not state.get("unlocked") or state.get("locked") or state.get("loginwindow_active"):
        return "no unlocked logged-in sandbox session (lock/loginwindow)"
    permissions = report.get("permissions")
    if not isinstance(permissions, dict):
        return "host permission report missing"
    missing = [
        key
        for key in ("accessibility_trusted", "screen_recording", "listen_access")
        if permissions.get(key) is not True
    ]
    if missing:
        return "actual macOS permissions not granted: " + ",".join(missing)
    cua = report.get("cua")
    if (
        not isinstance(cua, dict)
        or cua.get("signature_valid") is not True
        or cua.get("release_identity") is not True
    ):
        return "signed /Applications/CuaDriver.app release identity did not verify"
    return None


def step_bridge(host_app: Path | None) -> dict[str, Any]:
    if host_app is None:
        return _blocked("built DeskAgent.app not found; run xcodebuild -scheme DeskAgent")
    executable = host_app / "Contents" / "MacOS" / "DeskAgent"
    if not executable.is_file():
        return _blocked("DeskAgent.app executable is missing")
    resources = host_app / "Contents" / "Resources"
    has_python = (resources / "python" / "bin" / "python3.12").is_file() or bool(
        os.environ.get("DESKAGENT_SELFTEST_PYTHON")
    )
    has_worker = (resources / "worker" / "worker.py").is_file() or bool(
        os.environ.get("DESKAGENT_SELFTEST_WORKER")
    )
    has_site = (resources / "site-packages").is_dir() or bool(
        os.environ.get("DESKAGENT_SELFTEST_SITE")
    )
    if not (has_python and has_worker and has_site):
        return _blocked(
            "DeskAgent.app is not packaged with the bundled arm64 Python 3.12 worker "
            "(run make mac-package or set DESKAGENT_SELFTEST_PYTHON/WORKER/SITE)"
        )
    with tempfile.TemporaryDirectory(prefix="deskagent-live-bridge-") as temp:
        try:
            result = subprocess.run(
                [str(executable), "--bridge-selftest"],
                cwd=str(REPO_ROOT),
                env=_sanitized_env(temp),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return _failed(f"host bridge self-test could not run: {type(exc).__name__}")
    lines = [line for line in result.stdout.splitlines() if line.strip()]
    try:
        summary = json.loads(lines[-1]) if lines else {}
    except json.JSONDecodeError:
        summary = {}
    if (
        result.returncode == 0
        and summary.get("selftest") == "ok"
        and summary.get("nonce") is True
        and summary.get("task_ack") is True
        and summary.get("stop_pipe") is True
        and summary.get("closed_descriptor_failure") is True
    ):
        return _passed(
            "bundled host launched worker via Process/private pipes: nonce handshake, task ack, priority stop pipe exit and closed-descriptor failure verified"
        )
    return _failed(
        f"bridge self-test failed rc={result.returncode} summary={summary} stderr={result.stderr[-400:]}"
    )


def _fixture_config(
    root: Path,
    *,
    target_id: int,
    fault: str | None,
    tenant: str,
) -> tuple[dict[str, Any], Path, Path, str]:
    from bench.apps.desktop.boundary import default_desktop_config
    from bench.apps.desktop.seed import build_desktop_seed

    seed = build_desktop_seed(
        seed=7,
        tenant=tenant,
        query="",
        target_id=target_id,
        fault=fault,
    )
    secret = secrets.token_urlsafe(32)
    state_path = root / "desktop_state.json"
    ledger_path = root / "ledger.sqlite3"
    port_file = root / "desktop.port"
    ready_file = root / "desktop.ready"
    config = default_desktop_config(
        state_path=state_path,
        ledger_path=ledger_path,
        port_file=port_file,
        ready_file=ready_file,
        session_secret=secret,
        records=list(seed.main_records),
        sibling_records=list(seed.sibling_records),
        fault=fault,
        target_id=target_id,
    )
    config_path = root / "desktop_config.json"
    return config, config_path, ready_file, secret


def _http_json(
    port: int,
    secret: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"X-Session": secret, "Accept": "application/json"}
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        headers["Content-Type"] = "application/json"
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        parsed = json.loads(data.decode("utf-8")) if data else {}
        return response.status, parsed if isinstance(parsed, dict) else {}
    finally:
        connection.close()


class _LaunchedFixture:
    def __init__(
        self, launch: Any, private_root: Path, ledger_path: Path, config_path: Path
    ) -> None:
        self.launch = launch
        self.private_root = private_root
        self.ledger_path = ledger_path
        self.config_path = config_path

    def teardown(self) -> None:
        self.launch.teardown(2.0)


def _launch_fixture(
    fixture_app: Path,
    fixture_executable: Path,
    *,
    target_id: int,
    fault: str | None,
    tenant: str,
) -> _LaunchedFixture:
    from bench.apps.desktop.boundary import launch_desktop_fixture

    root = Path(
        tempfile.mkdtemp(
            prefix="deskagent-live-fixture-",
            dir="/tmp/opencode" if Path("/tmp/opencode").is_dir() else None,
        )
    )
    os.chmod(root, 0o700)
    private_root = root / "private"
    private_root.mkdir(mode=0o700)
    (private_root / "home").mkdir(mode=0o700)
    log_dir = root / "logs"
    log_dir.mkdir(mode=0o700)
    config, config_path, ready_file, secret = _fixture_config(
        private_root, target_id=target_id, fault=fault, tenant=tenant
    )
    os.environ["DESKAGENT_APPKIT_FIXTURE"] = str(fixture_executable)
    config_text = json.dumps(config, sort_keys=True, separators=(",", ":")) + "\n"
    config_path.write_text(config_text, encoding="utf-8")
    os.chmod(config_path, 0o600)
    launch = launch_desktop_fixture(
        config=config,
        config_path=config_path,
        private_root=private_root,
        ready_file=ready_file,
        log_dir=log_dir,
        startup_timeout_s=10.0,
        ready_timeout_s=15.0,
    )
    # Store secret via an attribute without exposing it in repr/detail.
    launch._deskagent_secret = secret
    (root / "fixture_app_path").write_text(str(fixture_app), encoding="utf-8")
    return _LaunchedFixture(launch, private_root, Path(str(config["ledger_path"])), config_path)


def _bring_fixture_front(
    fixture_app: Path, host_executable: Path, temp: str, title: str
) -> dict[str, Any] | None:
    deadline = time.monotonic() + 8.0
    attempt = 0
    while time.monotonic() < deadline:
        if attempt == 0:
            with contextlib.suppress(Exception):
                subprocess.run(
                    ["/usr/bin/open", "-a", str(fixture_app)],
                    env=_sanitized_env(temp),
                    capture_output=True,
                    timeout=10,
                    check=False,
                )
        report, error = _run_host_probe(host_executable, temp)
        if error is None and isinstance(report, dict):
            front = report.get("front")
            if isinstance(front, dict) and isinstance(front.get("matches"), list):
                matches = [item for item in front["matches"] if isinstance(item, dict)]
                if len(matches) == 1 and matches[0].get("title") == title:
                    return report
        attempt += 1
        time.sleep(0.5)
    return None


def _cua_window_state(
    pid: int,
    expected_title: str,
) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    from deskagent.drivers.desktop import CuaClient, load_desktop_profile

    manifest = load_desktop_profile().manifest
    client = CuaClient(manifest)
    client.start()
    try:
        listed = client.list_windows(pid=pid, on_screen_only=True, timeout_s=10.0)
        windows = listed.structured.get("windows") if listed.ok else None
        if not isinstance(windows, list):
            raise RuntimeError("Cua list_windows failed or returned malformed data")
        candidates = [
            item
            for item in windows
            if isinstance(item, dict) and item.get("title") == expected_title
        ]
        if len(candidates) != 1:
            raise RuntimeError(
                f"Cua list_windows did not uniquely identify fixture window ({len(candidates)})"
            )
        window = candidates[0]
        window_id = window.get("window_id")
        if type(window_id) is not int:
            raise RuntimeError("Cua fixture window_id is missing")
        state = client.get_window_state(
            pid=pid,
            window_id=window_id,
            tree_format="elements",
            include_screenshot=True,
            max_image_dimension=0,
            timeout_s=15.0,
        )
        if not state.ok:
            raise RuntimeError("Cua get_window_state was refused")
        return client, window, dict(state.structured)
    except Exception:
        client.close()
        raise


def _find_target_element(elements: Any, record_id: int) -> dict[str, Any] | None:
    if not isinstance(elements, list):
        return None
    for item in elements:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label", ""))
        value = str(item.get("value", ""))
        description = str(item.get("description", ""))
        text = " ".join((label, value, description))
        if f"#{record_id}" in text and isinstance(item.get("element_token"), str):
            return item
    return None


def _ledger_confirmations(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    connection = sqlite3.connect(ledger_path, timeout=5)
    try:
        rows = connection.execute("SELECT kind, data FROM events ORDER BY seq").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        connection.close()
    events: list[dict[str, Any]] = []
    for kind, data_text in rows:
        try:
            data = json.loads(data_text)
        except (TypeError, json.JSONDecodeError):
            data = {}
        events.append({"kind": kind, "data": data if isinstance(data, dict) else {}})
    return events


def step_cua_fixture(host_app: Path | None, fixture_app: Path | None) -> dict[str, Any]:
    if host_app is None:
        return _blocked("built DeskAgent.app is not available for host probe")
    if fixture_app is None:
        return _blocked(
            "built DeskAgentFixture.app is not available; run xcodebuild -scheme Fixture"
        )
    host_executable = host_app / "Contents" / "MacOS" / "DeskAgent"
    fixture_executable = fixture_app / "Contents" / "MacOS" / "DeskAgentFixture"
    with tempfile.TemporaryDirectory(prefix="deskagent-live-cua-") as temp:
        report, error = _run_host_probe(host_executable, temp)
        if error is not None:
            return _blocked(error)
        assert report is not None
        blocked = _preflight_probe(report)
        if blocked is not None:
            return _blocked(blocked)
    target_id = 101
    tenant = "tenant-live"
    title = "Records — DeskAgent Fixture"
    launched = _launch_fixture(
        fixture_app, fixture_executable, target_id=target_id, fault=None, tenant=tenant
    )
    try:
        launch = launched.launch
        secret = launch._deskagent_secret
        status, state = _http_json(launch.port, secret, "GET", "/state")
        if status != 200:
            return _failed(f"fixture GET /state returned {status}")
        windows = state.get("windows")
        if not isinstance(windows, list) or not windows:
            return _failed("fixture state has no main window")
        main_state = windows[0]
        if (
            not isinstance(main_state, dict)
            or main_state.get("id") != "main"
            or main_state.get("selected_record") is not None
        ):
            return _failed("fixture initial state is malformed")
        ready = json.loads((launched.private_root / "desktop.ready").read_text(encoding="utf-8"))
        fixture_pid = int(ready["pid"])
        with tempfile.TemporaryDirectory(prefix="deskagent-live-focus-") as temp:
            front_report = _bring_fixture_front(fixture_app, host_executable, temp, title)
        if front_report is None:
            return _blocked(
                "fixture window did not become the unique foreground window (WindowServer activation unavailable)"
            )
        client = None
        try:
            client, _window, structured = _cua_window_state(fixture_pid, title)
            snapshot = structured.get("snapshot_id")
            if not isinstance(snapshot, str) or not snapshot:
                return _failed("real Cua get_window_state returned no snapshot_id")
            elements = structured.get("elements")
            target = _find_target_element(elements, target_id)
            if target is None:
                labels = [
                    str(item.get("label", ""))
                    for item in (elements if isinstance(elements, list) else [])
                    if isinstance(item, dict)
                ][:20]
                return _failed(
                    f"real CUA element tree did not expose target record #{target_id}: {labels}"
                )
            token = target.get("element_token")
            pid = fixture_pid
            window_id = int(
                next(
                    item["window_id"]
                    for item in client.list_windows(
                        pid=pid, on_screen_only=True, timeout_s=10.0
                    ).structured.get("windows", [])
                    if isinstance(item, dict) and item.get("title") == title
                )
            )
            clicked = client.click(
                pid=pid, window_id=window_id, element_token=str(token), timeout_s=10.0
            )
            if not clicked.ok:
                return _failed(
                    f"real Cua semantic click refused: {clicked.refusal_code or clicked.error_code}"
                )
            deadline = time.monotonic() + 5.0
            selected: Any = None
            while time.monotonic() < deadline:
                status, state = _http_json(launch.port, secret, "GET", "/state")
                windows = state.get("windows") if status == 200 else None
                if isinstance(windows, list) and windows and isinstance(windows[0], dict):
                    selected = windows[0].get("selected_record")
                    if selected == target_id:
                        break
                time.sleep(0.15)
            if selected != target_id:
                return _failed(
                    f"fixture selected_record did not become {target_id} after Cua click (got {selected!r})"
                )
            confirmations = [
                event
                for event in _ledger_confirmations(launched.ledger_path)
                if event.get("kind") == "desktop_select"
                and event.get("data", {}).get("record_id") == target_id
                and event.get("data", {}).get("confirmed") is True
            ]
            if not confirmations:
                return _failed("fixture ledger has no confirmed desktop_select event")
            return _passed(
                "real Cua get_window_state snapshot and semantic click mutated fixture state; ledger confirmation verified"
            )
        except Exception as exc:
            return _failed(f"real Cua fixture check failed: {type(exc).__name__}: {exc}")
        finally:
            if client is not None:
                client.close()
    finally:
        launched.teardown()


def step_retina(host_app: Path | None, fixture_app: Path | None) -> dict[str, Any]:
    if host_app is None:
        return _blocked("built DeskAgent.app is not available for host probe")
    if fixture_app is None:
        return _blocked(
            "built DeskAgentFixture.app is not available; run xcodebuild -scheme Fixture"
        )
    host_executable = host_app / "Contents" / "MacOS" / "DeskAgent"
    fixture_executable = fixture_app / "Contents" / "MacOS" / "DeskAgentFixture"
    with tempfile.TemporaryDirectory(prefix="deskagent-live-retina-") as temp:
        report, error = _run_host_probe(host_executable, temp)
        if error is not None:
            return _blocked(error)
        assert report is not None
        blocked = _preflight_probe(report)
        if blocked is not None:
            return _blocked(blocked)
        displays = report.get("displays", {}).get("displays")
        if not isinstance(displays, list) or not displays:
            return _failed("host probe reported no displays")
        scales = [float(item.get("scale", 1.0)) for item in displays if isinstance(item, dict)]
        retina_displays = [
            item
            for item in displays
            if isinstance(item, dict) and float(item.get("scale", 1.0)) >= 2.0
        ]
        if not retina_displays:
            return _blocked(f"no 2x Retina display attached (scales={scales})")
    from deskagent.drivers.desktop import (
        FrameTransform,
        decode_png,
        validate_snapshot_geometry,
    )
    from deskagent.drivers.desktop.macos import _parse_window_info, display_layout_from_host

    target_id = 102
    tenant = "tenant-retina"
    title = "Records — DeskAgent Fixture"
    launched = _launch_fixture(
        fixture_app, fixture_executable, target_id=target_id, fault=None, tenant=tenant
    )
    try:
        launch = launched.launch
        secret = launch._deskagent_secret
        ready = json.loads((launched.private_root / "desktop.ready").read_text(encoding="utf-8"))
        fixture_pid = int(ready["pid"])
        with tempfile.TemporaryDirectory(prefix="deskagent-live-retina-focus-") as temp:
            if _bring_fixture_front(fixture_app, host_executable, temp, title) is None:
                return _blocked("fixture window did not become the unique foreground window")
            report, error = _run_host_probe(host_executable, temp)
            if error is not None or report is None:
                return _blocked(error or "host probe failed")
        front = report.get("front", {})
        matches = front.get("matches") if isinstance(front, dict) else None
        if not isinstance(matches, list) or len(matches) != 1:
            return _failed("host probe did not return one unique fixture window")
        layout = display_layout_from_host(report["displays"])
        session = report["session"]["session"]
        entry = matches[0]
        window = _parse_window_info(
            entry,
            layout=layout,
            boot_id=str(session["boot_id"]),
            display_id=int(entry["display_id"]),
        )
        monitor = layout.unique_monitor_for_bounds(window.bounds)
        if monitor is None or float(monitor.scale) < 2.0:
            return _blocked("fixture window is not on a 2x Retina display")
        client = None
        try:
            client, _cua_window, _structured = _cua_window_state(fixture_pid, title)
            get_state = client.get_window_state(
                pid=fixture_pid,
                window_id=_cua_window["window_id"],
                tree_format="elements",
                include_screenshot=True,
                max_image_dimension=0,
                timeout_s=15.0,
            )
            if len(get_state.images) != 1:
                return _failed("real Cua get_window_state returned no unique Retina screenshot")
            raw = decode_png(get_state.images[0].data)
            geometry = validate_snapshot_geometry(
                structured=get_state.structured,
                window=window,
                layout=layout,
                raw_image=raw,
            )
            if geometry.frame_scale != float(monitor.scale):
                return _failed("Cua snapshot geometry scale does not match Retina display scale")
            transform = FrameTransform(
                window_width=geometry.screenshot_width,
                window_height=geometry.screenshot_height,
                driver_width=geometry.driver_width,
                driver_height=geometry.driver_height,
                encoded_width=geometry.screenshot_width,
                encoded_height=geometry.screenshot_height,
                scale=base_scale(window.scale),
                driver_units="window_pixels",
            )
            elements = get_state.structured.get("elements")
            target = _find_target_element(elements, target_id)
            if target is None:
                return _failed("Retina fixture target record control was not exposed by CUA")
            screenshot_frame = target.get("screenshot_frame")
            if not isinstance(screenshot_frame, dict):
                return _failed("Retina fixture target has no screenshot_frame pixel bounds")
            px = int(screenshot_frame["x"]) + max(0, int(screenshot_frame["width"]) // 2)
            py = int(screenshot_frame["y"]) + max(0, int(screenshot_frame["height"]) // 2)
            driver_point = transform.map_pixel(px, py)
            frame = target.get("frame")
            if isinstance(frame, dict) and window.bounds.width > 0:
                expected_local = (
                    int(frame["x"]) + int(frame["width"]) // 2 - window.bounds.x,
                    int(frame["y"]) + int(frame["height"]) // 2 - window.bounds.y,
                )
                if (
                    abs(driver_point[0] - expected_local[0]) > 3
                    or abs(driver_point[1] - expected_local[1]) > 3
                ):
                    return _failed(
                        f"Retina pixel/point mapping disagrees with AX frame ({driver_point} vs {expected_local})"
                    )
            click = client.click(
                pid=fixture_pid,
                window_id=int(_cua_window["window_id"]),
                x=driver_point[0],
                y=driver_point[1],
                timeout_s=10.0,
            )
            if not click.ok:
                return _failed(
                    f"real Cua Retina coordinate click refused: {click.refusal_code or click.error_code}"
                )
            deadline = time.monotonic() + 5.0
            selected: Any = None
            while time.monotonic() < deadline:
                status, state = _http_json(launch.port, secret, "GET", "/state")
                windows = state.get("windows") if status == 200 else None
                if isinstance(windows, list) and windows and isinstance(windows[0], dict):
                    selected = windows[0].get("selected_record")
                    if selected == target_id:
                        break
                time.sleep(0.15)
            if selected != target_id:
                return _failed(
                    f"Retina coordinate click did not mutate fixture selected_record to {target_id} (got {selected!r})"
                )
            return _passed(
                f"Retina {monitor.scale:g}x snapshot metadata and pixel/point mapping verified with coordinate click"
            )
        except Exception as exc:
            return _failed(f"Retina coordinate check failed: {type(exc).__name__}: {exc}")
        finally:
            if client is not None:
                client.close()
    finally:
        launched.teardown()


def base_scale(scale: float) -> float:
    return float(scale)


def step_focus(host_app: Path | None, fixture_app: Path | None) -> dict[str, Any]:
    if host_app is None:
        return _blocked("built DeskAgent.app is not available for host probe")
    if fixture_app is None:
        return _blocked(
            "built DeskAgentFixture.app is not available; run xcodebuild -scheme Fixture"
        )
    host_executable = host_app / "Contents" / "MacOS" / "DeskAgent"
    fixture_executable = fixture_app / "Contents" / "MacOS" / "DeskAgentFixture"
    with tempfile.TemporaryDirectory(prefix="deskagent-live-focus-") as temp:
        report, error = _run_host_probe(host_executable, temp)
        if error is not None:
            return _blocked(error)
        assert report is not None
        blocked = _preflight_probe(report)
        if blocked is not None:
            return _blocked(blocked)
    launched = _launch_fixture(
        fixture_app,
        fixture_executable,
        target_id=103,
        fault="duplicate_windows",
        tenant="tenant-focus",
    )
    try:
        launch = launched.launch
        secret = launch._deskagent_secret
        status, state = _http_json(launch.port, secret, "GET", "/state")
        if status != 200 or not isinstance(state.get("windows"), list):
            return _failed("duplicate fixture did not return state")
        if len(state["windows"]) != 2:
            return _failed("duplicate fixture state does not include two windows")
        with tempfile.TemporaryDirectory(prefix="deskagent-live-focus-") as temp:
            subprocess.run(
                ["/usr/bin/open", "-a", str(fixture_app)],
                env=_sanitized_env(temp),
                capture_output=True,
                timeout=10,
                check=False,
            )
            deadline = time.monotonic() + 8.0
            observed_matches: list[Any] | None = None
            while time.monotonic() < deadline:
                report, error = _run_host_probe(host_executable, temp)
                if error is None and isinstance(report, dict):
                    front = report.get("front", {})
                    matches = front.get("matches") if isinstance(front, dict) else None
                    session = report.get("session", {}).get("session", {})
                    if (
                        isinstance(matches, list)
                        and isinstance(session, dict)
                        and session.get("unlocked")
                    ):
                        # The duplicate same-title/same-bounds focused window must
                        # never be resolved by order; require ambiguity rejection.
                        frontmost = front.get("frontmost", {}) if isinstance(front, dict) else {}
                        if (
                            isinstance(frontmost, dict)
                            and frontmost.get("bundle_id") == "local.deskagent.fixture"
                        ):
                            observed_matches = matches
                            break
                time.sleep(0.4)
        if observed_matches is None:
            return _blocked("duplicate fixture could not be observed as the foreground app")
        if observed_matches:
            return _failed(
                f"duplicate same-title/same-bounds window was matched instead of rejected ({len(observed_matches)})"
            )
        return _passed(
            "duplicate same-title/same-bounds foreground windows were rejected as ambiguous"
        )
    finally:
        launched.teardown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ticket 09 live macOS acceptance runner")
    parser.add_argument("--only", choices=STEP_NAMES, action="append")
    parser.add_argument("--report-file")
    args = parser.parse_args(argv)
    blocked_reason = _platform_blocked()
    if blocked_reason is not None:
        report = {
            "status": "blocked",
            "blocked": [blocked_reason],
            "steps": {},
            "platform": {
                "system": platform.system(),
                "machine": platform.machine(),
                "version": platform.mac_ver()[0],
            },
        }
        print(json.dumps(report, sort_keys=True))
        return 2
    steps = list(args.only) if args.only else list(STEP_NAMES)
    host = _host_app()
    fixture = _fixture_app()
    results: dict[str, Any] = {}
    for name in steps:
        if name == "bridge":
            results[name] = step_bridge(host)
        elif name == "cua-fixture":
            results[name] = step_cua_fixture(host, fixture)
        elif name == "retina":
            results[name] = step_retina(host, fixture)
        elif name == "focus":
            results[name] = step_focus(host, fixture)
    statuses = [item.get("status") for item in results.values()]
    overall = (
        "failed" if "failed" in statuses else ("blocked" if "blocked" in statuses else "passed")
    )
    report = {
        "status": overall,
        "steps": results,
        "platform": {
            "system": platform.system(),
            "machine": platform.machine(),
            "version": platform.mac_ver()[0],
        },
    }
    if args.report_file:
        Path(args.report_file).write_text(
            json.dumps(report, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(json.dumps(report, sort_keys=True))
    return 1 if overall == "failed" else (2 if overall == "blocked" else 0)


if __name__ == "__main__":
    raise SystemExit(main())
