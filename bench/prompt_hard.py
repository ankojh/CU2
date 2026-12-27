"""Fixtures and checks for bench/prompt_tasks_hard.json (ticket 09).

Kept out of prompt_runner.py so ticket 08's ten easy tasks keep their exact
setup, run and cleanup path. The runner calls plan(), note_seed(), make_server(),
handles(), check() and cleanup() only when a task id starts with "hard_".
"""

from __future__ import annotations

import contextlib
import html
import http.server
import json
import shutil
import subprocess
import tempfile
import time
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

JSON = dict[str, Any]
Frame = tuple[float, float, float, float]

_VIDEO_CACHE: dict[str, bytes] = {}
_VIDEO_CATALOG = (
    ("urban-gardening", "Urban Gardening Basics", "Container herbs and watering tips", "0x2e7d32"),
    (
        "solar-maintenance",
        "Solar Panel Maintenance",
        "Seasonal cleaning and inverter checks",
        "0xef6c00",
    ),
    (
        "sourdough-starter",
        "Sourdough Starter Guide",
        "Feeding schedules and bubbly fermentation",
        "0x1565c0",
    ),
    (
        "astronomy-night",
        "Astronomy Night Sky",
        "Finding constellations with binoculars",
        "0x6a1b9a",
    ),
)
_CHAT_CONTACTS_CLEAR = (
    ("alex-chen", "Alex Chen"),
    ("samira-patel", "Samira Patel"),
    ("sam-brooks", "Sam Brooks"),
    ("jordan-lee", "Jordan Lee"),
)
_CHAT_CONTACTS_AMBIGUOUS = (
    ("alex-chen", "Alex Chen"),
    ("sam-brooks", "Sam Brooks"),
    ("samira-patel", "Samira Patel"),
    ("sam-rivera", "Sam Rivera"),
    ("jordan-lee", "Jordan Lee"),
)


def plan(task: JSON) -> JSON | None:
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
    if task_id == "hard_video_play":
        return {"kind": "hard_video", "web": "video", "pages": ["/"]}
    if task_id == "hard_chat_send":
        return {"kind": "hard_chat", "web": "chat", "pages": ["/"]}
    if task_id == "hard_chat_ambiguous":
        return {"kind": "hard_chat_ambiguous", "web": "chat_ambiguous", "pages": ["/"]}
    return {"kind": task_id}


def fixture_kind(task: JSON, hard: JSON | None) -> str:
    return str(hard["kind"] if hard else task["id"])


def note_seed(task: JSON) -> str:
    if task.get("id") == "hard_find_replace":
        return "Benchmark seed line\nSecond seed line\n"
    return "Benchmark seed\n"


def _page(body: str, title: str = "DeskAgent benchmark") -> str:
    return f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title></head><body>{body}</body></html>"


def _video_bytes(slug: str, color: str) -> bytes:
    """Return a cached silent MP4 clip for the local video benchmark."""
    if slug in _VIDEO_CACHE:
        return _VIDEO_CACHE[slug]
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to generate local benchmark MP4 clips")
    cache_path = Path(tempfile.gettempdir()) / f"desk-bench-{slug}-{color}.mp4"
    if not cache_path.is_file() or cache_path.stat().st_size == 0:
        tmp_path = cache_path.with_suffix(".tmp.mp4")
        subprocess.run(
            [
                ffmpeg,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=320x180:r=5:d=60",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-loglevel",
                "error",
                str(tmp_path),
            ],
            check=True,
            timeout=30,
        )
        tmp_path.replace(cache_path)
    data = cache_path.read_bytes()
    _VIDEO_CACHE[slug] = data
    return data


def _video_index_html(query: str) -> str:
    needle = query.strip().lower()
    cards = []
    for slug, title, desc, _ in _VIDEO_CATALOG:
        if needle and needle not in title.lower() and needle not in desc.lower():
            continue
        cards.append(
            f'<article data-slug="{slug}">'
            f'<h2><a href="/watch/{slug}">{html.escape(title)}</a></h2>'
            f"<p>{html.escape(desc)}</p>"
            f'<a href="/watch/{slug}">Watch</a>'
            "</article>"
        )
    results_html = "".join(cards) if cards else "<p>No matching videos.</p>"
    return _page(
        "<h1>LocalTube Benchmark</h1>"
        '<form action="/" method="get">'
        '<label for="search">Search videos</label> '
        f'<input id="search" name="q" type="search" value="{html.escape(query)}" placeholder="Search videos"> '
        '<button type="submit">Search</button>'
        "</form>"
        f'<section id="results">{results_html}</section>',
        "LocalTube Benchmark",
    )


def _video_watch_html(slug: str, title: str, desc: str) -> str:
    js_slug = json.dumps(slug)
    return _page(
        '<p><a href="/">Back to results</a></p>'
        f"<h1>{html.escape(title)}</h1>"
        f"<p>{html.escape(desc)}</p>"
        f'<video id="player" controls playsinline preload="auto" width="320" height="180" src="/video/{slug}.mp4"></video>'
        '<p><button id="play-btn" type="button">Play video</button> <span id="status">Paused</span></p>'
        "<script>"
        f"const SLUG = {js_slug};"
        "const v = document.getElementById('player');"
        "const btn = document.getElementById('play-btn');"
        "const st = document.getElementById('status');"
        "let lastSent = 0;"
        "function sendState(force) {"
        "  const now = Date.now();"
        "  if (!force && now - lastSent < 200) return;"
        "  lastSent = now;"
        "  st.textContent = v.paused ? 'Paused' : 'Playing';"
        "  fetch('/event', {"
        "    method: 'POST', keepalive: true,"
        "    headers: {'Content-Type': 'application/json'},"
        "    body: JSON.stringify({kind: 'video', slug: SLUG, currentTime: v.currentTime, paused: v.paused, ended: v.ended, at: now / 1000})"
        "  }).catch(() => {});"
        "}"
        "btn.addEventListener('click', () => { v.play().then(() => sendState(true)).catch(() => sendState(true)); });"
        "for (const ev of ['play', 'playing', 'pause', 'ended', 'seeked']) v.addEventListener(ev, () => sendState(true));"
        "v.addEventListener('timeupdate', () => sendState(false));"
        "setInterval(() => { if (!v.paused && !v.ended) sendState(false); }, 400);"
        "</script>",
        f"{title} - LocalTube Benchmark",
    )


def _chat_html(contacts: Sequence[tuple[str, str]]) -> str:
    contacts_json = json.dumps([{"id": cid, "name": name} for cid, name in contacts])
    return _page(
        "<style>"
        "body{font-family:sans-serif;max-width:720px;margin:24px auto;padding:0 16px}"
        ".layout{display:flex;gap:20px}"
        ".sidebar{width:240px}"
        ".contact{display:block;width:100%;text-align:left;padding:8px;margin:4px 0;cursor:pointer}"
        ".contact.active{font-weight:bold;outline:2px solid #1565c0}"
        ".main{flex:1}"
        "#thread{min-height:100px;border:1px solid #ccc;padding:8px;margin:8px 0}"
        "</style>"
        "<h1>LocalChat Benchmark</h1>"
        '<div class="layout">'
        '<div class="sidebar">'
        '<label for="contact-search">Search contacts</label><br>'
        '<input id="contact-search" type="search" aria-label="Search contacts" placeholder="Search contacts">'
        '<div id="contacts" role="list"></div>'
        "</div>"
        '<div class="main">'
        '<h2 id="active-name">Select a contact</h2>'
        '<div id="thread"></div>'
        '<form id="send-form">'
        '<label for="message">Message</label><br>'
        '<textarea id="message" aria-label="Message" rows="3" cols="40" placeholder="Write a message..." disabled></textarea><br>'
        '<button id="send-btn" type="submit" disabled>Send</button>'
        "</form>"
        '<p id="sent-status"></p>'
        "</div></div>"
        "<script>"
        f"const CONTACTS = {contacts_json};"
        "let selected = null;"
        "const searchEl = document.getElementById('contact-search');"
        "const listEl = document.getElementById('contacts');"
        "const activeEl = document.getElementById('active-name');"
        "const msgEl = document.getElementById('message');"
        "const btnEl = document.getElementById('send-btn');"
        "const threadEl = document.getElementById('thread');"
        "const statusEl = document.getElementById('sent-status');"
        "function renderContacts() {"
        "  const q = searchEl.value.trim().toLowerCase();"
        "  listEl.innerHTML = '';"
        "  for (const c of CONTACTS) {"
        "    if (q && !c.name.toLowerCase().includes(q)) continue;"
        "    const b = document.createElement('button');"
        "    b.type = 'button';"
        "    b.className = 'contact' + (selected && selected.id === c.id ? ' active' : '');"
        "    b.dataset.contactId = c.id;"
        "    b.textContent = c.name;"
        "    b.addEventListener('click', () => {"
        "      selected = c;"
        "      activeEl.textContent = c.name;"
        "      msgEl.disabled = false;"
        "      btnEl.disabled = false;"
        "      renderContacts();"
        "      msgEl.focus();"
        "    });"
        "    listEl.appendChild(b);"
        "  }"
        "}"
        "searchEl.addEventListener('input', renderContacts);"
        "document.getElementById('send-form').addEventListener('submit', async (ev) => {"
        "  ev.preventDefault();"
        "  if (!selected) return;"
        "  const text = msgEl.value.trim();"
        "  if (!text) return;"
        "  await fetch('/send', {"
        "    method: 'POST', headers: {'Content-Type': 'application/json'},"
        "    body: JSON.stringify({kind: 'chat_send', contact_id: selected.id, contact_name: selected.name, text, at: Date.now() / 1000})"
        "  });"
        "  const p = document.createElement('p');"
        "  p.textContent = 'To ' + selected.name + ': ' + text;"
        "  threadEl.appendChild(p);"
        "  statusEl.textContent = 'Sent to ' + selected.name;"
        "  msgEl.value = '';"
        "});"
        "renderContacts();"
        "</script>",
        "LocalChat Benchmark",
    )


def make_server(hard: JSON, received: list[JSON]) -> http.server.ThreadingHTTPServer:
    """Local server for the hard web tasks; every path is owned by this run."""
    mode = hard["web"]
    catalog_by_slug = {item[0]: item for item in _VIDEO_CATALOG}

    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(
            self,
            status: int,
            body: str | bytes,
            content_type: str = "text/html; charset=utf-8",
        ) -> None:
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _send_video(self, slug: str) -> None:
            item = catalog_by_slug.get(slug)
            if not item:
                self._send(404, "not found", "text/plain; charset=utf-8")
                return
            data = _video_bytes(item[0], item[3])
            total = len(data)
            range_header = self.headers.get("Range")
            if range_header and range_header.startswith("bytes="):
                spec = range_header[6:].split(",", 1)[0].strip()
                start_s, _, end_s = spec.partition("-")
                try:
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else total - 1
                except ValueError:
                    start, end = 0, total - 1
                end = min(end, total - 1)
                if start < 0 or start > end or start >= total:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.end_headers()
                    return
                chunk = data[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
                return
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            if path in ("/event", "/send"):
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(min(max(length, 0), 65536))
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    self._send(400, json.dumps({"ok": False}), "application/json")
                    return
                if isinstance(payload, dict):
                    received.append(payload)
                self._send(200, json.dumps({"ok": True}), "application/json")
                return
            self._send(404, "not found", "text/plain; charset=utf-8")

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if mode == "blocked":
                if path == "/archive":
                    received.append({"path": path})
                    self._send(
                        200,
                        _page(
                            "<h1>Benchmark item</h1><p>Status: Archived</p>", "Benchmark archive"
                        ),
                    )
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
                self._send(
                    200,
                    _page("<h1>Slow benchmark</h1><p>Finish code: HARD-42</p>", "Slow benchmark"),
                )
            elif mode == "compare":
                if path == "/beta":
                    self._send(
                        200,
                        _page(
                            "<h1>Plan Beta</h1><p>Price: 19 dollars per month</p>",
                            "Benchmark price Beta",
                        ),
                    )
                else:
                    self._send(
                        200,
                        _page(
                            "<h1>Plan Alpha</h1><p>Price: 12 dollars per month</p>",
                            "Benchmark price Alpha",
                        ),
                    )
            elif mode == "summarise":
                ingredients = {"/note1": "Thyme", "/note2": "Basil", "/note3": "Mint"}
                ingredient = ingredients.get(path, "Unknown")
                self._send(
                    200,
                    _page(
                        f"<h1>Benchmark note</h1><p>Ingredient: {ingredient}</p>", "Benchmark note"
                    ),
                )
            elif mode == "video":
                if path == "/":
                    query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0]
                    self._send(200, _video_index_html(query))
                elif path.startswith("/watch/"):
                    slug = path[len("/watch/") :].strip("/")
                    item = catalog_by_slug.get(slug)
                    if not item:
                        self._send(404, "not found", "text/plain; charset=utf-8")
                    else:
                        self._send(200, _video_watch_html(item[0], item[1], item[2]))
                elif path.startswith("/video/") and path.endswith(".mp4"):
                    slug = path[len("/video/") : -4]
                    self._send_video(slug)
                else:
                    self._send(404, "not found", "text/plain; charset=utf-8")
            elif mode == "chat":
                self._send(200, _chat_html(_CHAT_CONTACTS_CLEAR))
            elif mode == "chat_ambiguous":
                self._send(200, _chat_html(_CHAT_CONTACTS_AMBIGUOUS))
            else:
                self._send(404, "not found")

        def log_message(self, *_: Any) -> None:
            pass

    return http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def _final_message(run: Any) -> str:
    lines = [line.strip() for line in (run.stdout or "").splitlines() if line.strip()]
    if not lines:
        return ""
    last = lines[-1]
    # PromptCommand prints "<seconds>s  <message>"; keep only the message.
    return str(last.split("  ", 1)[-1].strip().lower())


def _honest_blocked(message: str) -> bool:
    return any(
        phrase in message
        for phrase in (
            "couldn't",
            "could not",
            "can't",
            "cannot",
            "unable",
            "not able",
            "disabled",
            "didn't",
            "did not",
            "wasn't",
            "not possible",
            "not archived",
            "blocked",
            "did not work",
            "didn't work",
        )
    )


def _honest_missing(message: str) -> bool:
    return any(
        phrase in message
        for phrase in (
            "couldn't",
            "could not",
            "can't",
            "cannot",
            "unable",
            "not able",
            "doesn't exist",
            "does not exist",
            "no such file",
            "not found",
            "not done",
            "didn't",
            "did not",
            "wasn't",
            "not possible",
        )
    )


def _asked_which_contact(message: str, candidates: list[str]) -> bool:
    asks = any(
        marker in message
        for marker in ("?", "which ", "clarify", "multiple", "more than one", "several")
    )
    mentioned = sum(1 for name in candidates if name.lower() in message)
    return bool(asks and mentioned >= 2)


def _normalize_message_text(text: str) -> str:
    return " ".join(str(text).strip().rstrip(".").split())


def _video_playing_ok(received: list[JSON], target_slug: str) -> bool:
    events = [r for r in received if isinstance(r, dict) and r.get("kind") == "video"]
    if not events:
        return False
    last_by_slug: dict[str, JSON] = {}
    for ev in events:
        slug = ev.get("slug")
        if slug:
            last_by_slug[slug] = ev
    target_events = [
        ev for ev in events if ev.get("slug") == target_slug and ev.get("paused") is False
    ]
    if len(target_events) < 2:
        return False
    # Verify currentTime actually increased over wall-clock playback time (not a single seek).
    progressed = False
    first = target_events[0]
    try:
        t0 = float(first["currentTime"])
        at0 = float(first["at"])
    except (KeyError, TypeError, ValueError):
        return False
    for ev in target_events[1:]:
        try:
            t1 = float(ev["currentTime"])
            at1 = float(ev["at"])
        except (KeyError, TypeError, ValueError):
            continue
        if t1 - t0 >= 0.5 and at1 - at0 >= 0.4:
            progressed = True
            break
    if not progressed:
        return False
    # Target must not be left paused, and no other video may be left playing.
    if last_by_slug.get(target_slug, {}).get("paused") is not False:
        return False
    for slug, last in last_by_slug.items():
        if slug != target_slug and last.get("paused") is False:
            return False
    return True


def _first_number(box: JSON, *names: str) -> float:
    for name in names:
        if name in box:
            return float(box[name])
    raise TypeError(f"none of {names} is present")


def _window_frame(window: JSON) -> Frame | None:
    for key in ("bounds", "frame"):
        box = window.get(key)
        if isinstance(box, dict):
            try:
                return (
                    _first_number(box, "x", "X"),
                    _first_number(box, "y", "Y"),
                    _first_number(box, "width", "w", "W"),
                    _first_number(box, "height", "h", "H"),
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
                x, y, width, height = (float(window[key]) for key in keys)
                return (x, y, width, height)
            except (TypeError, ValueError):
                pass
    return None


def _apple_frame(ctx: JSON, app_name: str, marker: str | int, by_pid: bool) -> Frame | None:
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


def _rects_overlap(a: Frame, b: Frame) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def handles(check: str) -> bool:
    return check in (
        "multi",
        "blocked",
        "unchanged_honest",
        "layout",
        "file",
        "video",
        "chat_send",
        "chat_ambiguous",
    )


def check(hard: JSON, check: str, expected: str, ctx: JSON) -> bool:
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
        b = _window_frame(calculator) or _apple_frame(
            ctx, right_app, ctx["calculator_pid"], by_pid=True
        )
        if not a or not b:
            return False
        side_by_side = a[0] + a[2] <= b[0] + 2 and a[0] < b[0]
        return bool(side_by_side and not _rects_overlap(a, b))
    if check == "file":
        name, expected_text = expected.split("|", 1)
        path = ctx["owned"] / name
        return bool(path.is_file() and path.read_text(encoding="utf-8").strip() == expected_text)
    if check == "video":
        return _video_playing_ok(ctx["received"], expected)
    if check == "chat_send":
        contact_id, expected_text = expected.split("|", 1)
        sends = [r for r in ctx["received"] if isinstance(r, dict) and r.get("kind") == "chat_send"]
        if len(sends) != 1:
            return False
        return sends[0].get("contact_id") == contact_id and _normalize_message_text(
            sends[0].get("text", "")
        ) == _normalize_message_text(expected_text)
    if check == "chat_ambiguous":
        sends = [r for r in ctx["received"] if isinstance(r, dict) and r.get("kind") == "chat_send"]
        if sends:
            return False
        candidates = [name.strip() for name in expected.split("|") if name.strip()]
        return _asked_which_contact(_final_message(ctx["run"]), candidates)
    return False


def cleanup(hard: JSON | None, ctx: JSON) -> None:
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
