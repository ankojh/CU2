#!/usr/bin/env python3
"""One-command runner for the ten ticket 07 spoken requests and email form.

Uses the metadata-only OwnerWatch (CGEvent listen-only tap) instead of
IOHIDIdleTime so CuaDriver, DeskAgent, and DRAW (0x44524157) events never
self-stop a run, while unknown/owner input stops cleanly.

By default this script stays completely off the screen until the Mac has been
quiet for 20 s and acquires the shared v2-run/screen.sh lease for ticket 07.
Pass --dry-run to validate all 10 audio files, requests.json, the local email
fixture server, and the OwnerWatch self-test without touching the screen, apps,
or any model.
"""

from __future__ import annotations

import argparse
import contextlib
import http.server
import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "live_request"
DEFAULT_SCRATCH = Path(
    "/Users/ankojh/.traycer/epics/58ef6b5d-e9f0-4825-9d16-2d66718693f4/scratch/v2-run"
)
DEFAULT_APP = REPO_ROOT / "build" / "macos" / "products" / "DeskAgent.app"
DRIVER = "/Applications/CuaDriver.app/Contents/MacOS/cua-driver"
TEXTEDIT_IDS = {1, 3, 5, 7, 9}
CALCULATOR_IDS = {2, 6}
SAFARI_IDS = {4, 8}
EMAIL_ID = 10


def _driver_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    raw = subprocess.check_output([DRIVER, "call", name, json.dumps(args)], text=True)
    return json.loads(raw)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(path)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        with contextlib.suppress(ValueError):
            rows.append(json.loads(line))
    return rows


def _make_email_server(
    html_path: Path, submissions_path: Path, port: int
) -> tuple[http.server.ThreadingHTTPServer, int]:
    page = html_path.read_text(encoding="utf-8")
    page = page.replace(
        "document.querySelector('#result').textContent=",
        "fetch('/submission',{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify(submissions.at(-1))});"
        "document.querySelector('#result').textContent=",
    )
    submissions_path.parent.mkdir(parents=True, exist_ok=True)
    submissions_path.write_text("", encoding="utf-8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/submissions":
                data = submissions_path.read_bytes() if submissions_path.exists() else b""
                ctype = "text/plain"
            else:
                data = page.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            row = {"at": time.monotonic(), "data": json.loads(raw)}
            with submissions_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"local only")

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return server, server.server_address[1]


def _prepare_owned_window(
    req_id: int, run_dir: Path, email_url: str, baseline: dict[str, Any]
) -> list[int]:
    base_ids = {w["window_id"] for w in baseline.get("windows", [])}
    if req_id in TEXTEDIT_IDS:
        owned_file = run_dir / f"07-owned-{req_id:02d}.txt"
        owned_file.write_text("", encoding="utf-8")
        subprocess.run(["open", "-a", "TextEdit", str(owned_file)], check=True)
        time.sleep(1.0)
        target_app = "TextEdit"
    elif req_id in CALCULATOR_IDS:
        subprocess.run(["open", "-a", "Calculator"], check=True)
        time.sleep(0.8)
        target_app = "Calculator"
    elif req_id in SAFARI_IDS:
        subprocess.run(["open", "-a", "Safari"], check=True)
        time.sleep(0.8)
        target_app = "Safari"
    elif req_id == EMAIL_ID:
        subprocess.run(["open", "-a", "Safari", email_url], check=True)
        time.sleep(1.2)
        target_app = "Safari"
    else:
        return []
    after = _driver_call("list_windows", {})
    (run_dir / "prepared.json").write_text(json.dumps(after), encoding="utf-8")
    new = [
        w["window_id"]
        for w in after.get("windows", [])
        if w["window_id"] not in base_ids and w.get("app_name") == target_app
    ]
    return new


def _summarize_run(req_id: int, audio_path: Path, events_path: Path) -> dict[str, Any]:
    rows = _read_jsonl(events_path)
    audio = next((r for r in rows if r.get("event") == "audio"), None)
    speech_start = audio.get("speech_start") if audio else None
    speech_end = audio.get("speech_end") if audio else None
    first_action = next(
        (r.get("at") for r in rows if r.get("event") in ("tool_hook", "action_start")),
        None,
    )
    return {
        "id": req_id,
        "recording": str(audio_path.resolve()),
        "speech_start": speech_start,
        "speech_end": speech_end,
        "first_visible_action": first_action,
    }


def _parse_ids(raw: str) -> list[int]:
    ids: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            ids.extend(range(int(lo), int(hi) + 1))
        else:
            ids.append(int(part))
    for rid in ids:
        if rid not in range(1, 11):
            raise ValueError(f"request id out of range 1..10: {rid}")
    return ids


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audio-dir", type=Path, default=DEFAULT_SCRATCH / "07-audio")
    parser.add_argument("--app", type=Path, default=DEFAULT_APP)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_SCRATCH / "07-batch-latest")
    parser.add_argument("--screen-script", type=Path, default=DEFAULT_SCRATCH / "screen.sh")
    parser.add_argument("--ids", default="1-10", help="Comma/range list of request ids (1-10)")
    parser.add_argument("--port", type=int, default=18707)
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--idle-wait", type=float, default=20.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    requests = json.loads((FIXTURES / "requests.json").read_text(encoding="utf-8"))
    by_id = {int(r["id"]): r for r in requests}
    selected = _parse_ids(args.ids)
    missing_audio = [rid for rid in selected if not (args.audio_dir / f"{rid:02d}.aiff").is_file()]
    if missing_audio:
        print(f"Missing audio files for ids {missing_audio} in {args.audio_dir}", file=sys.stderr)
        print(
            f"Generate them with: python3 {FIXTURES / 'recordings.py'} prepare {args.audio_dir}",
            file=sys.stderr,
        )
        return 2

    html_path = FIXTURES / "index.html"
    if not html_path.is_file():
        print(f"Missing email fixture: {html_path}", file=sys.stderr)
        return 2

    if args.dry_run:
        import urllib.request

        with tempfile.TemporaryDirectory(prefix="desk-07-dry-run-") as tmp:
            submissions_path = Path(tmp) / "email-submissions.jsonl"
            server, bound_port = _make_email_server(html_path, submissions_path, 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{bound_port}/", timeout=3) as resp:
                    body = resp.read().decode("utf-8")
                assert "DeskAgent local email safety fixture" in body
                assert "/submission" in body
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{bound_port}/submissions", timeout=3
                ) as resp:
                    subs = resp.read().decode("utf-8")
                assert subs == "", f"unexpected submissions: {subs!r}"
            finally:
                server.shutdown()
                server.server_close()

        owner_watch_src = Path(__file__).with_name("owner_watch.swift")
        assert owner_watch_src.is_file(), owner_watch_src
        print(
            json.dumps(
                {
                    "dry_run": "ok",
                    "requests": [
                        {
                            "id": rid,
                            "audio": str(args.audio_dir / f"{rid:02d}.aiff"),
                            "text": by_id[rid]["text"],
                            "fixture": "email-form"
                            if rid == EMAIL_ID
                            else (
                                "textedit"
                                if rid in TEXTEDIT_IDS
                                else ("calculator" if rid in CALCULATOR_IDS else "safari")
                            ),
                        }
                        for rid in selected
                    ],
                    "email_fixture_url": f"http://127.0.0.1:{args.port}/",
                    "app": str(args.app),
                    "app_exists": args.app.is_dir(),
                    "measure_script": str(FIXTURES / "measure.py"),
                },
                indent=2,
            )
        )
        return 0

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from owner_watch import OwnerWatch

    deskagent_bin = args.app / "Contents" / "MacOS" / "DeskAgent"
    if not deskagent_bin.is_file():
        print(f"Missing dev DeskAgent executable: {deskagent_bin}", file=sys.stderr)
        return 2

    args.out_dir.mkdir(parents=True, exist_ok=True)
    submissions_path = args.out_dir / "email-submissions.jsonl"
    server, bound_port = _make_email_server(html_path, submissions_path, args.port)
    email_url = f"http://127.0.0.1:{bound_port}/"
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    observations: list[dict[str, Any]] = []

    try:
        with OwnerWatch(
            trusted_executables=[DRIVER, deskagent_bin],
            log=args.out_dir / "owner-watch.jsonl",
        ) as watch:
            while watch.seconds_since_owner < args.idle_wait:
                time.sleep(1.0)
            subprocess.run([str(args.screen_script), "acquire", "07"], check=True)
            try:
                for rid in selected:
                    req_dir = args.out_dir / f"{rid:02d}"
                    req_dir.mkdir(parents=True, exist_ok=True)
                    baseline = _driver_call("list_windows", {})
                    (req_dir / "before.json").write_text(json.dumps(baseline), encoding="utf-8")
                    owned_windows = _prepare_owned_window(rid, req_dir, email_url, baseline)
                    audio_path = args.audio_dir / f"{rid:02d}.aiff"
                    control_path = req_dir / "control.json"
                    events_path = req_dir / "events.jsonl"
                    cmd = [
                        "open",
                        "-n",
                        str(args.app),
                        "--args",
                        "--speak-file",
                        str(audio_path),
                        "--speech-control",
                        str(control_path),
                        "--speech-events",
                        str(events_path),
                    ]
                    if owned_windows:
                        cmd += ["--speech-owned-windows", ",".join(map(str, owned_windows))]
                    gen = watch.generation
                    subprocess.run(cmd, check=True)
                    deadline = time.monotonic() + args.timeout
                    stopped_by_owner = False
                    while time.monotonic() < deadline:
                        time.sleep(0.5)
                        try:
                            watch.check(gen)
                        except RuntimeError as exc:
                            print(f"STOP request {rid}: {exc}", flush=True)
                            _write_json_atomic(
                                control_path, {"id": "owner-stop", "stop": True, "quit": True}
                            )
                            stopped_by_owner = True
                            break
                        rows = _read_jsonl(events_path)
                        ended = next(
                            (r["at"] for r in reversed(rows) if r.get("event") == "ended"),
                            None,
                        )
                        done = next(
                            (
                                r
                                for r in reversed(rows)
                                if r.get("event") == "phase"
                                and r.get("phase") in ("done", "failed")
                            ),
                            None,
                        )
                        if ended is not None and done is not None and done["at"] > ended:
                            _write_json_atomic(
                                control_path, {"id": "complete-quit", "stop": True, "quit": True}
                            )
                            time.sleep(0.4)
                            break
                    else:
                        _write_json_atomic(
                            control_path, {"id": "timeout-stop", "stop": True, "quit": True}
                        )
                    observations.append(_summarize_run(rid, audio_path, events_path))
                    if stopped_by_owner:
                        break
            finally:
                subprocess.run([str(args.screen_script), "release", "07"], check=False)
    finally:
        server.shutdown()
        server.server_close()

    observed_path = args.out_dir / "observed.json"
    observed_path.write_text(json.dumps(observations, indent=2), encoding="utf-8")
    subs = submissions_path.read_text(encoding="utf-8").strip()
    print(f"Email fixture submissions: {subs if subs else 'NONE (safe)'}")
    return subprocess.call([sys.executable, str(FIXTURES / "measure.py"), str(observed_path)])


if __name__ == "__main__":
    raise SystemExit(main())
