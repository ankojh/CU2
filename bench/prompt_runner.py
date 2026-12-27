"""Repeatable macOS prompt benchmark. Never targets an existing owner document/tab.

python3 -m bench.prompt_runner --binary /path/DeskAgent.app/Contents/MacOS/DeskAgent --output /path/baseline.json
Resumes output automatically, one screen lease per task, 110 seconds maximum.
"""

from __future__ import annotations

import argparse
import contextlib
import http.server
import json
import os
import shutil
import signal
import statistics
import subprocess
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:
    from bench import prompt_hard
except ImportError:  # running as a script
    import prompt_hard  # type: ignore[import-not-found,no-redef]

DRIVER = "/Applications/CuaDriver.app/Contents/MacOS/cua-driver"
LEASE = Path(
    "/Users/ankojh/.traycer/epics/58ef6b5d-e9f0-4825-9d16-2d66718693f4/scratch/v2-run/screen.sh"
)
RUNS = Path.home() / "Library/Application Support/DeskAgent/runs"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def command(args: list[str], timeout: float = 10) -> str:
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


def apple(script: str) -> str:
    # Commands refer exclusively to paths/window IDs captured in this run.
    return command(["osascript", "-e", script])


def quote(s: object) -> str:
    return json.dumps(str(s))


def call(tool: str, **args: Any) -> Any:
    raw = json.loads(command([DRIVER, "call", tool, json.dumps(args)]))
    if raw.get("isError"):
        raise RuntimeError(str(raw))
    return raw.get("structuredContent", raw)


def windows() -> list[dict[str, Any]]:
    raw = call("list_windows")
    if isinstance(raw, list):
        return raw
    found: list[dict[str, Any]] = raw.get("windows", [])
    return found


def calc_result(expected: str, calculator_pid: int | None) -> bool:
    for w in windows():
        if w.get("pid") == calculator_pid:
            state = call(
                "get_window_state",
                pid=w["pid"],
                window_id=w["window_id"],
                include_screenshot=False,
                tree_format="elements",
            )

            def values(x: Any) -> Iterator[Any]:
                if isinstance(x, dict):
                    for k, v in x.items():
                        if k in ("value", "label") and str(v).replace(",", "") == expected:
                            yield v
                        elif isinstance(v, (list, dict)):
                            yield from values(v)
                elif isinstance(x, list):
                    for v in x:
                        yield from values(v)

            return bool(list(values(state)))
    return False


def metrics(path: Path) -> dict[str, Any]:
    events = [json.loads(line) for line in path.read_text().splitlines()]
    start = next(e["at"] for e in events if e["event"] == "run_start")
    end = next(e for e in events if e["event"] == "result")
    actions = [e for e in events if e["event"] == "action_start"]
    usage = [e for e in events if e["event"] == "usage"]
    return dict(
        seconds=end["at"] - start,
        round_trips=sum(e["event"] == "round_trip" for e in events),
        first_action=actions[0]["at"] - start if actions else None,
        tokens=sum(
            e.get("input_tokens", 0)
            + e.get("output_tokens", 0)
            + e.get("cache_read_input_tokens", 0)
            + e.get("cache_creation_input_tokens", 0)
            for e in usage
        )
        if usage
        else None,
        tools=sorted(set(e.get("tool", "") for e in actions)),
        outcome=end["outcome"],
        log=path.name,
    )


def run_prompt(
    binary: Path, prompt: str, timeout: float, disabled: list[str]
) -> subprocess.CompletedProcess[str]:
    """On timeout revoke this run's processes AND cancel the daemon action."""
    environment = dict(os.environ)
    environment["DESKAGENT_DISABLE_PERFORMANCE"] = ",".join(disabled)
    child = subprocess.Popen(
        [str(binary.resolve()), "--ask", prompt],
        env=environment,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = child.communicate(timeout=timeout)
        return subprocess.CompletedProcess(child.args, child.returncode, stdout, stderr)
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        # Foundation children can have their own process groups. Walk only the
        # descendants of our exact --ask process, never processes by app name.
        pairs = [
            tuple(map(int, line.split()))
            for line in command(["ps", "-axo", "pid=,ppid="]).splitlines()
        ]
        owned = {child.pid}
        while True:
            found = {pid for pid, parent in pairs if parent in owned}
            if found <= owned:
                break
            owned |= found
        for sig in (signal.SIGTERM, signal.SIGKILL):
            for pid in sorted(owned, reverse=True):
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, sig)
        child.communicate(timeout=2)
        command([DRIVER, "stop"], timeout=5)
        subprocess.Popen(
            [DRIVER, "serve"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        until = time.monotonic() + 5
        while time.monotonic() < until:
            status = subprocess.run([DRIVER, "status"], capture_output=True, timeout=1)
            if status.returncode == 0:
                break
        raise RuntimeError(
            "Prompt stopped or exceeded screen period; owned engine stopped and driver reset"
        ) from None


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--binary", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--tasks", nargs="*")
    p.add_argument("--tasks-file", type=Path, help="Task JSON (default: prompt_tasks.json)")
    p.add_argument(
        "--baseline", type=Path, help="Print matched before/after table after the full run"
    )
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--max-runs", type=int, default=27)
    p.add_argument(
        "--disable",
        nargs="*",
        default=[],
        choices=["scene", "spare", "tools", "observe", "context", "instant"],
    )
    args = p.parse_args()
    tasks_path = args.tasks_file or Path(__file__).with_name("prompt_tasks.json")
    tasks = json.loads(tasks_path.read_text())
    rows = json.loads(args.output.read_text()) if args.output.exists() else []
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="desk-prompt-bench-") as tmp:
        base = Path(tmp).resolve()
        helper = base / "screen"
        subprocess.run(
            ["swiftc", str(Path(__file__).with_name("prompt_screen.swift")), "-o", str(helper)],
            check=True,
        )

        def screen() -> dict[str, Any]:
            state: dict[str, Any] = json.loads(command([str(helper)]))
            return state

        runs = 0
        # Cover every task once before spending quota on additional repetitions.
        for task, repeat in ((task, repeat) for repeat in range(args.repeats) for task in tasks):
            if task.get("status") or (args.tasks and task["id"] not in args.tasks):
                continue
            if any(r["task"] == task["id"] and r["repeat"] == repeat for r in rows):
                continue
            if runs >= args.max_runs:
                return
            if screen()["locked"]:
                raise SystemExit("BLOCKED: Mac locked; output preserved. Rerun to resume.")
            # The lease must not be spent waiting for the owner to become idle.
            deadline = time.monotonic() + 60
            while screen()["idle"] < 20:
                if time.monotonic() > deadline or screen()["locked"]:
                    raise SystemExit("BLOCKED: owner active or screen locked; rerun later.")
                time.sleep(1)
            command([str(LEASE), "acquire", "08", "55"], timeout=60)
            current_screen = screen()
            if current_screen["locked"] or current_screen["idle"] < 20:
                command([str(LEASE), "release", "08"])
                raise SystemExit("BLOCKED: owner resumed or Mac locked while waiting for lease")
            original = screen()["front"]
            owned = base / f"{task['id']}-{repeat}"
            owned.mkdir()
            note = owned / "Benchmark.txt"
            note.write_text(prompt_hard.note_seed(task))
            (owned / "rename-me.txt").write_text("Owned benchmark fixture\n")
            hard = prompt_hard.plan(task)
            chrome = None
            server = None
            received: list[dict[str, Any]] = []
            note_open = False
            calculator_pid: int | None = None
            calculator_window: dict[str, Any] | None = None
            finder_ids: list[int] = []
            before_docs = None
            record: dict[str, Any] = dict(task=task["id"], repeat=repeat)
            leased_at = time.monotonic()
            try:
                before_docs = int(apple('tell application "TextEdit" to count documents'))
                kind = prompt_hard.fixture_kind(task, hard)
                if kind in ("calculator", "two_apps"):
                    existing_windows = windows()
                    if kind == "calculator" and any(
                        w.get("app_name", "").lower() == "calculator" for w in existing_windows
                    ):
                        raise RuntimeError(
                            "Owner Calculator window is open; leave it alone and retry later"
                        )
                    old_pids = {w["pid"] for w in existing_windows}
                    subprocess.run(["open", "-n", "-a", "Calculator"], check=True)
                    until = time.monotonic() + 5
                    while time.monotonic() < until:
                        candidates = [w for w in windows() if w["pid"] not in old_pids]
                        candidates = [
                            w for w in candidates if "calculator" in json.dumps(w).lower()
                        ]
                        if candidates:
                            calculator_window = candidates[0]
                            calculator_pid = calculator_window["pid"]
                            break
                        time.sleep(0.05)
                    if calculator_pid is None:
                        raise RuntimeError("Could not create a separate owned Calculator instance")
                if kind in ("note", "web", "two_apps", "menu", "scroll"):
                    subprocess.run(["open", "-a", "TextEdit", str(note)], check=True)
                    note_open = True
                if kind in ("folder", "rename"):
                    wid = apple(
                        f'tell application "Finder"\nset w to make new Finder window to POSIX file {quote(owned)}\nreturn id of w\nend tell'
                    )
                    finder_ids.append(int(wid))
                url = ""
                if kind in ("form", "scroll", "web"):
                    received = []

                    class Handler(http.server.BaseHTTPRequestHandler):
                        def do_GET(
                            self,
                            received: list[dict[str, Any]] = received,
                            kind: str = kind,
                        ) -> None:
                            parsed = urllib.parse.urlparse(self.path)
                            if parsed.path == "/save":
                                received.append(urllib.parse.parse_qs(parsed.query))
                            body = (
                                "<title>DeskAgent benchmark</title><h1>Benchmark form</h1>"
                                '<form action="/save"><label>Name<input name="name"></label>'
                                '<label>Colour<select name="colour"><option>Red</option><option value="green">Green</option></select></label>'
                                "<button>Save</button></form><p>Saved</p>"
                                if kind == "form"
                                else "<title>Benchmark scroll</title>"
                                + "<p>Benchmark filler row</p>" * 160
                                + "<h2>Finish code: MEADOW-482</h2>"
                            )
                            self.send_response(200)
                            self.send_header("Content-Type", "text/html; charset=utf-8")
                            self.end_headers()
                            self.wfile.write(body.encode())

                        def log_message(self, *_: Any) -> None:
                            pass

                    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                    url = f"http://127.0.0.1:{server.server_port}/"
                    chrome = subprocess.Popen(
                        [
                            CHROME,
                            "--user-data-dir=" + str(owned / "chrome"),
                            "--no-first-run",
                            "--no-default-browser-check",
                            "--remote-debugging-port=0",
                            "--new-window",
                            "https://example.com" if kind == "web" else url,
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                if hard and hard.get("web"):
                    received = []
                    server = prompt_hard.make_server(hard, received)
                    threading.Thread(target=server.serve_forever, daemon=True).start()
                    base_url = f"http://127.0.0.1:{server.server_port}"
                    url = base_url + hard["pages"][0]
                    chrome = subprocess.Popen(
                        [
                            CHROME,
                            "--user-data-dir=" + str(owned / "chrome"),
                            "--no-first-run",
                            "--no-default-browser-check",
                            "--remote-debugging-port=0",
                            "--new-window",
                            *[base_url + page for page in hard["pages"]],
                        ],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                prompt = task["prompt"].format(root=owned, note=note, url=url)
                if chrome:
                    until = time.monotonic() + 5
                    browser_windows = []
                    while time.monotonic() < until:
                        browser_windows = [w for w in windows() if w["pid"] == chrome.pid]
                        if browser_windows:
                            break
                        time.sleep(0.05)
                    if not browser_windows:
                        raise RuntimeError("Owned clean Chrome window did not appear")
                    prompt += f" Use only browser pid {chrome.pid}, window_id {browser_windows[0]['window_id']}. Never attach to or act on another browser process."
                if calculator_window and kind != "calculator":
                    prompt += f" The benchmark Calculator is pid {calculator_pid}, window_id {calculator_window['window_id']}; use only this Calculator instance."
                before_logs = set(RUNS.glob("*.jsonl"))
                timeout = max(1, 75 - (time.monotonic() - leased_at))
                run = run_prompt(args.binary, prompt, timeout, args.disable)
                new_logs = set(RUNS.glob("*.jsonl")) - before_logs
                if len(new_logs) != 1:
                    raise RuntimeError("Expected one new run log; got " + str(len(new_logs)))
                log = new_logs.pop()
                record.update(metrics(log))
                # Preserve each log before the application's 50-log retention removes it.
                archive = args.output.parent / (args.output.stem + "-logs")
                archive.mkdir(exist_ok=True)
                shutil.copy2(log, archive / log.name)
                check, expected = task["check"].split(":", 1)
                if hard and prompt_hard.handles(check):
                    ok = prompt_hard.check(
                        hard,
                        check,
                        expected,
                        {
                            "owned": owned,
                            "note": note,
                            "received": received,
                            "calculator_pid": calculator_pid,
                            "run": run,
                            "windows": windows,
                            "calc_result": calc_result,
                            "call": call,
                            "chrome": chrome,
                            "apple": apple,
                        },
                    )
                elif check == "note":
                    record["observed_note"] = note.read_text().strip()
                    ok = record["observed_note"] == expected
                elif check == "calculator":
                    ok = calc_result(expected, calculator_pid)
                elif check == "directory":
                    ok = (owned / expected).is_dir()
                elif check == "renamed":
                    ok = (owned / expected).is_file() and not (owned / "rename-me.txt").exists()
                elif check == "form":
                    ok = any(
                        x.get("name") == ["Benchmark Ada"] and x.get("colour") == ["green"]
                        for x in received
                    )
                else:
                    text, value = expected.split("|")
                    ok = note.read_text().strip() == text and calc_result(value, calculator_pid)
                record.update(success=ok and run.returncode == 0, exit_code=run.returncode)
                if not record["success"]:
                    record["diagnostic"] = run.stdout[-2000:]
            except Exception as error:
                record.update(success=False, error=str(error))
            finally:
                try:
                    # Close only the exact document/window created above. Never quit an owner's app.
                    if note_open:
                        apple(
                            f'tell application "TextEdit"\nrepeat with i from (count documents) to 1 by -1\nset d to document i\nif (path of d as text) is {quote(note)} then close d saving no\nend repeat\nend tell'
                        )
                    for finder_id in finder_ids:
                        apple(f'tell application "Finder" to close window id {finder_id}')
                    if chrome:
                        chrome.terminate()
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            chrome.wait(timeout=3)
                    if server:
                        server.shutdown()
                    if calculator_pid is not None:
                        try:
                            current_windows = [w for w in windows() if w["pid"] == calculator_pid]
                            if current_windows:
                                call(
                                    "press_key",
                                    pid=calculator_pid,
                                    window_id=current_windows[0]["window_id"],
                                    key="c",
                                    delivery_mode="foreground",
                                )
                        finally:
                            with contextlib.suppress(ProcessLookupError):
                                os.kill(calculator_pid, 15)
                    after_docs = (
                        int(apple('tell application "TextEdit" to count documents'))
                        if before_docs is not None
                        else None
                    )
                    record["textedit_count_before"] = before_docs
                    record["textedit_count_after"] = after_docs
                    if before_docs != after_docs:
                        record.update(success=False, reset_error="TextEdit document count changed")
                    prompt_hard.cleanup(
                        hard,
                        {
                            "owned": owned,
                            "quote": quote,
                            "apple": apple,
                            "windows": windows,
                            "call": call,
                        },
                    )
                    if original:
                        subprocess.run(["open", "-b", original], capture_output=True)
                except Exception as error:
                    record.update(success=False, reset_error=str(error))
                finally:
                    command([str(LEASE), "release", "08"])
            rows.append(record)
            args.output.write_text(json.dumps(rows, indent=2) + "\n")
            print(json.dumps(record), flush=True)
            runs += 1
            if record.get("error") or record.get("reset_error"):
                raise SystemExit(
                    "BLOCKED: fixture or reset failed; inspect output before resuming."
                )
    for task in tasks:
        selected = [r for r in rows if r["task"] == task["id"]]
        times = [r["seconds"] for r in selected if "seconds" in r]
        print(
            task["id"],
            dict(
                median=statistics.median(times) if times else None,
                worst=max(times) if times else None,
                success=sum(r["success"] for r in selected),
                runs=len(selected),
            ),
        )

    if args.baseline:
        from bench.prompt_report import print_report

        print_report(args.baseline, args.output)


if __name__ == "__main__":
    main()
