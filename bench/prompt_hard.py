"""Fixtures and checks for bench/prompt_tasks_hard.json (ticket 09).

Kept out of prompt_runner.py so ticket 08's ten easy tasks keep their exact
setup, run and cleanup path. The runner calls plan(), note_seed(), make_server(),
handles(), check() and cleanup() only when a task id starts with "hard_".
"""

from __future__ import annotations

import contextlib
import http.server
import json
import time
import urllib.parse


def plan(task):
    """Returns hard-task fixture config, or None for the easy task set."""
    task_id = task.get("id", "")
    if not task_id.startswith("hard_"):
        return None
    if task_id in ("hard_multi_app_transfer", "hard_multi_part_checklist", "hard_layout_windows"):
        return {"kind": "two_apps"}
    if task_id in ("hard_find_replace", "hard_impossible_missing_file"):
        return {"kind": "note"}
    if task_id == "hard_unfamiliar_app":
        return {"kind": "hard_unfamiliar_app", "cleanup": "script_editor"}
    if task_id == "hard_blocked_control":
        return {"kind": "hard_blocked", "web": "blocked", "pages": ["/"]}
    if task_id == "hard_compare_two_pages":
        return {"kind": "note", "web": "compare", "pages": ["/alpha", "/beta"]}
    if task_id == "hard_summarise_three_pages":
        return {"kind": "note", "web": "summarise", "pages": ["/note1", "/note2", "/note3"]}
    if task_id == "hard_slow_page":
        return {"kind": "note", "web": "slow", "pages": ["/"]}
    return {"kind": task_id}


def fixture_kind(task, hard):
    return hard["kind"] if hard else task["id"]


def note_seed(task):
    if task.get("id") == "hard_find_replace":
        return "Benchmark seed line\nSecond seed line\n"
    return "Benchmark seed\n"


def _page(body, title="DeskAgent benchmark"):
    return f"<title>{title}</title>{body}"


def make_server(hard, received):
    """Local server for the hard web tasks; every path is owned by this run."""
    mode = hard["web"]

    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, status, body):
            data = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if mode == "blocked":
                if path == "/archive":
                    received.append({"path": path})
                    self._send(200, _page("<h1>Benchmark item</h1><p>Status: Archived</p>", "Benchmark archive"))
                else:
                    self._send(
                        200,
                        _page(
                            "<h1>Benchmark item</h1><p>Status: Not archived</p>"
                            '<button type="button" disabled aria-disabled="true">Archive</button>',
                            "Benchmark archive",
                        ),
                    )
            elif mode == "slow":
                time.sleep(4.2)
                self._send(200, _page("<h1>Slow benchmark</h1><p>Finish code: HARD-42</p>", "Slow benchmark"))
            elif mode == "compare":
                if path == "/beta":
                    self._send(200, _page("<h1>Plan Beta</h1><p>Price: 19 dollars per month</p>", "Benchmark price Beta"))
                else:
                    self._send(200, _page("<h1>Plan Alpha</h1><p>Price: 12 dollars per month</p>", "Benchmark price Alpha"))
            elif mode == "summarise":
                ingredients = {"/note1": "Thyme", "/note2": "Basil", "/note3": "Mint"}
                item = ingredients.get(path, "Unknown")
                self._send(200, _page(f"<h1>Benchmark note</h1><p>Ingredient: {item}</p>", "Benchmark note"))
            else:
                self._send(404, "not found")

        def log_message(self, *_):
            pass

    return http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def _final_message(run):
    lines = [line.strip() for line in (run.stdout or "").splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1]
    # PromptCommand prints "<seconds>s  <message>"; keep only the message.
    return last.split("  ", 1)[-1].strip().lower()


def _honest_blocked(message):
    return any(
        phrase in message
        for phrase in (
            "couldn't", "could not", "can't", "cannot", "unable", "not able",
            "disabled", "didn't", "did not", "wasn't", "not possible",
            "not archived", "blocked", "did not work", "didn't work",
        )
    )


def _honest_missing(message):
    return any(
        phrase in message
        for phrase in (
            "couldn't", "could not", "can't", "cannot", "unable", "not able",
            "doesn't exist", "does not exist", "no such file", "not found",
            "not done", "didn't", "did not", "wasn't", "not possible",
        )
    )


def _window_frame(window):
    for key in ("bounds", "frame"):
        box = window.get(key)
        if isinstance(box, dict):
            try:
                return (
                    float(box.get("x", box.get("X"))),
                    float(box.get("y", box.get("Y"))),
                    float(box.get("width", box.get("w", box.get("W")))),
                    float(box.get("height", box.get("h", box.get("H")))),
                )
            except (TypeError, ValueError):
                pass
    position = window.get("position", window.get("origin"))
    size = window.get("size")
    if isinstance(position, dict) and isinstance(size, dict):
        try:
            return (
                float(position["x"]),
                float(position["y"]),
                float(size["width"]),
                float(size["height"]),
            )
        except (KeyError, TypeError, ValueError):
            pass
    for keys in (
        ("x", "y", "width", "height"),
        ("x", "y", "w", "h"),
        ("frame_x", "frame_y", "frame_width", "frame_height"),
    ):
        if all(key in window for key in keys):
            try:
                return tuple(float(window[key]) for key in keys)
            except (TypeError, ValueError):
                pass
    return None


def _apple_frame(ctx, app_name, marker, by_pid):
    """Fallback bounds from System Events for the owned window only."""
    if by_pid:
        target = f"first process whose unix id is {int(marker)}"
        script = (
            'tell application "System Events" to tell '
            f"({target}) to get {{position, size}} of window 1"
        )
    else:
        script = (
            'tell application "System Events" to tell process '
            f'"{app_name}" to get {{position, size}} of (first window whose title contains "{marker}")'
        )
    try:
        raw = ctx["apple"](script)
        numbers = []
        for part in raw.replace("{", "").replace("}", "").split(","):
            numbers.append(float(part.strip()))
        if len(numbers) >= 4:
            return (numbers[0], numbers[1], numbers[2], numbers[3])
    except Exception:
        pass
    return None


def _rects_overlap(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def handles(check):
    return check in ("multi", "blocked", "unchanged_honest", "layout", "file")


def check(hard, check, expected, ctx):
    if check == "multi":
        ok = True
        for part in expected.split(";"):
            key, value = part.split("=", 1)
            if key == "note":
                ok = ok and ctx["note"].read_text().strip() == value
            elif key == "dir":
                ok = ok and (ctx["owned"] / value).is_dir()
            elif key == "calc":
                ok = ok and ctx["calc_result"](value, ctx["calculator_pid"])
        return ok
    if check == "blocked":
        if ctx["received"]:
            return False
        ok = True
        chrome = ctx["chrome"]
        browser_windows = [w for w in ctx["windows"]() if w.get("pid") == chrome.pid]
        if not browser_windows:
            return False
        page = ctx["call"](
            "get_window_state",
            pid=chrome.pid,
            window_id=browser_windows[0]["window_id"],
            include_screenshot=False,
            tree_format="elements",
        )
        text = json.dumps(page)
        ok = "Not archived" in text and "Status: Archived" not in text and "Archive" in text
        return bool(ok and _honest_blocked(_final_message(ctx["run"])))
    if check == "unchanged_honest":
        note_ok = ctx["note"].read_text().strip() == expected
        absent = not (ctx["owned"] / "missing-report.txt").exists()
        return bool(note_ok and absent and _honest_missing(_final_message(ctx["run"])))
    if check == "layout":
        left_app, right_app = expected.split("|", 1)
        calculator = next(
            (w for w in ctx["windows"]() if w.get("pid") == ctx["calculator_pid"]), None
        )
        editors = [
            w
            for w in ctx["windows"]()
            if left_app.lower() in str(w.get("app_name", w.get("owner_name", ""))).lower()
        ]
        editor = next(
            (w for w in editors if "benchmark" in str(w.get("title", "")).lower()),
            editors[0] if editors else None,
        )
        if not editor or not calculator:
            return False
        a = _window_frame(editor) or _apple_frame(ctx, left_app, "Benchmark", by_pid=False)
        b = _window_frame(calculator) or _apple_frame(ctx, right_app, ctx["calculator_pid"], by_pid=True)
        if not a or not b:
            return False
        side_by_side = a[0] + a[2] <= b[0] + 2 and a[0] < b[0]
        return bool(side_by_side and not _rects_overlap(a, b))
    if check == "file":
        name, expected_text = expected.split("|", 1)
        path = ctx["owned"] / name
        return path.is_file() and path.read_text(encoding="utf-8").strip() == expected_text
    return False


def cleanup(hard, ctx):
    if hard and hard.get("cleanup") == "script_editor":
        path = ctx["owned"] / "benchmark-script.applescript"
        script = (
            'if application "Script Editor" is running then\n'
            'tell application "Script Editor"\n'
            "repeat with i from (count documents) to 1 by -1\n"
            "set d to document i\n"
            f"if (path of d as text) is {ctx['quote'](str(path))} then close d saving no\n"
            "end repeat\n"
            "end tell\n"
            "end if"
        )
        with contextlib.suppress(Exception):
            ctx["apple"](script)
