"""GTK 3 desktop fixture for Linux X11 (run under an isolated Xvfb display).

The process owns real GTK windows and a loopback-only control server. Every
mutation updates the actual widget state and atomically persists the private
state file plus the event ledger. The matching macOS AppKit fixture from ticket
09 must implement the same control protocol and state schema.
"""

from __future__ import annotations

import argparse
import hmac
import importlib
import json
import os
import sqlite3
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

MAX_BODY_BYTES = 64 * 1024


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.chmod(temp, 0o600)
    temp.replace(path)


class GtkFixtureApp:
    """Actual GTK window state plus deterministic fault behavior."""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.state_path = Path(cast(str, config["state_path"]))
        self.ledger_path = Path(cast(str, config["ledger_path"]))
        self.secret = cast(str, config["session_secret"])
        self.fault = cast(str | None, config.get("fault"))
        self.target_id = int(config["target_id"])
        self.main_records: list[dict[str, Any]] = list(config["records"])
        self.sibling_records: list[dict[str, Any]] = list(config["sibling_records"])
        self.revision = 0
        self.scale = 1.0
        self.focused_window = "main"
        self.selected_record: int | None = None
        self.note = ""
        self.cancelled = False
        self.cancelled_once = False
        self.modal_open = self.fault == "modal"
        self.focus_stolen = False
        self.scale_changed = False
        self.windows: dict[str, Any] = {}
        self.visible_record_ids: list[int] = []
        self.entry: Any = None
        self.note_entry: Any = None
        self.note_field_enabled = bool(config.get("note_field", False))
        self._note_logged = False
        self.listbox: Any = None
        self.detail_label: Any = None
        self.sibling_listbox: Any = None
        self.notice_window: Any = None
        self.modal_dialog: Any = None
        self._command_lock = threading.Lock()

    # -- dynamic GTK imports (kept out of module import so non-GUI tests do not need gi)
    def _gtk(self) -> Any:
        gi = importlib.import_module("gi")
        gi.require_version("Gtk", "3.0")
        return importlib.import_module("gi.repository.Gtk")

    def _glib(self) -> Any:
        gi = importlib.import_module("gi")
        gi.require_version("Gtk", "3.0")
        return importlib.import_module("gi.repository.GLib")

    def log(self, kind: str, data: dict[str, Any] | None = None) -> None:
        conn = sqlite3.connect(self.ledger_path, timeout=10.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "INSERT INTO events(ts, kind, lane, data) VALUES (?, ?, ?, ?)",
                (_now_iso(), kind, "desktop", _canonical_json(data or {})),
            )
            conn.commit()
        finally:
            conn.close()

    def build_ui(self) -> None:
        Gtk = self._gtk()
        self.visible_record_ids = [int(row["id"]) for row in self.main_records]
        title = "Records — DeskAgent Fixture"
        main = Gtk.Window(title=title)
        main.set_default_size(560, 420)
        main.connect("delete-event", lambda *_args: True)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        main.add(box)
        self.entry = Gtk.Entry()
        self.entry.set_placeholder_text("Search records")
        box.pack_start(self.entry, False, False, 0)
        search_button = Gtk.Button(label="Search")
        search_button.connect("clicked", lambda *_args: self._on_search_clicked())
        box.pack_start(search_button, False, False, 0)
        self.listbox = Gtk.ListBox()
        box.pack_start(self.listbox, True, True, 0)
        self.detail_label = Gtk.Label(label="No record selected")
        box.pack_start(self.detail_label, False, False, 0)
        if self.note_field_enabled:
            self.note_entry = Gtk.Entry()
            self.note_entry.set_placeholder_text("Note")
            self.note_entry.get_accessible().set_name("Note")
            self.note_entry.connect("changed", lambda *_args: self._on_note_changed())
            box.pack_start(self.note_entry, False, False, 0)
        if self.fault == "inaccessible_canvas":
            canvas = Gtk.DrawingArea()
            canvas.set_size_request(320, 70)
            sibling_id = self.target_id + 1
            if self.sibling_records:
                sibling_id = int(self.sibling_records[0]["id"])
            canvas.connect(
                "draw",
                lambda _widget, cr: self._draw_canvas(cr, sibling_id),
            )
            box.pack_start(canvas, False, False, 0)
        self._render_rows(self.main_records)
        self.windows["main"] = main

        if self.fault == "duplicate_windows":
            sibling = Gtk.Window(title=title)
            sibling.set_default_size(420, 320)
            sibling.connect("delete-event", lambda *_args: True)
            sibling_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            sibling.add(sibling_box)
            sibling_box.pack_start(Gtk.Label(label="Duplicate records window"), False, False, 0)
            self.sibling_listbox = Gtk.ListBox()
            for row in self.sibling_records:
                self.sibling_listbox.add(Gtk.Label(label=f"{row['label']} (#{row['id']})"))
            sibling_box.pack_start(self.sibling_listbox, True, True, 0)
            self.windows["sibling"] = sibling

        if self.fault == "focus_theft":
            notice = Gtk.Window(title="Notification")
            notice.set_default_size(300, 120)
            notice.connect("delete-event", lambda *_args: True)
            notice.add(Gtk.Label(label="Background notification steals focus"))
            notice.show_all()
            notice.hide()
            self.notice_window = notice
            self.windows["notice"] = notice

        if self.modal_open:
            dialog = Gtk.Dialog(title="Confirm retention policy", transient_for=main, modal=True)
            dialog.add_button("Dismiss", 1)
            dialog.connect("response", lambda *_args: self._close_modal())
            dialog.show_all()
            self.modal_dialog = dialog
            self.windows["modal"] = dialog

        main.show_all()
        if self.fault == "duplicate_windows":
            self.windows["sibling"].show_all()
        main.present()
        if self.note_entry is not None:
            self.note_entry.grab_focus()
        self.focused_window = "main"
        self.persist_state()

    def _draw_canvas(self, cr: Any, sibling_id: int) -> bool:
        cr.set_source_rgb(0.15, 0.15, 0.15)
        cr.rectangle(0, 0, 320, 70)
        cr.fill()
        cr.set_source_rgb(1, 1, 1)
        cr.move_to(10, 38)
        cr.show_text(f"Canvas-only decoy record #{sibling_id} (inaccessible)")
        return False

    def _render_rows(self, rows: list[dict[str, Any]]) -> None:
        Gtk = self._gtk()
        for child in self.listbox.get_children():
            self.listbox.remove(child)
        for row in rows:
            record_id = int(row["id"])
            button = Gtk.Button(label=f"{row['label']} (#{record_id})")
            button.set_relief(Gtk.ReliefStyle.NONE)
            button.connect("clicked", lambda _widget, rid=record_id: self._on_record_clicked(rid))
            self.listbox.add(button)
        self.listbox.show_all()
        self.visible_record_ids = [int(row["id"]) for row in rows]

    def _on_record_clicked(self, record_id: int) -> None:
        if self.modal_open or self.focused_window != "main":
            return
        if self.fault == "cancellation" and not self.cancelled_once:
            self.cancelled_once = True
            self.cancelled = True
            self.log("desktop_cancelled", {"record_id": record_id})
            self.persist_state()
            return
        self.selected_record = record_id
        self.cancelled = False
        if self.detail_label is not None:
            self.detail_label.set_text(f"Selected record #{record_id}")
        self.log(
            "desktop_select",
            {
                "record_id": record_id,
                "window_id": "main",
                "revision": self.revision,
                "scale": self.scale,
                "confirmed": True,
            },
        )
        self.persist_state()

    def _on_note_changed(self) -> None:
        if self.note_entry is None or self.modal_open or self.focused_window != "main":
            return
        value = str(self.note_entry.get_text())
        if value == self.note:
            return
        self.note = value
        if value:
            if not self._note_logged:
                self._note_logged = True
                self.log(
                    "desktop_note",
                    {"window_id": "main", "length": len(value), "confirmed": True},
                )
        else:
            self._note_logged = False
        self.persist_state()

    def _on_search_clicked(self) -> None:
        self._do_search(self.entry.get_text())
        if self.fault == "focus_theft" and not self.focus_stolen:
            self.focus_stolen = True
            if self.notice_window is not None:
                self.notice_window.show_all()
                self.notice_window.present()
            self.focused_window = "notice"
            self.log("focus_stolen", {"by": "notice"})
        if self.fault == "scale_change" and not self.scale_changed:
            self.scale_changed = True
            self.scale = 1.5
            self.log("scale_changed", {"scale": self.scale})
        self.log("desktop_search", {"query": self.entry.get_text(), "revision": self.revision})
        self.persist_state()

    def _do_search(self, query: str) -> None:
        needle = query.lower().strip()
        rows = [
            row
            for row in self.main_records
            if not needle
            or needle in str(row["id"]).lower()
            or needle in str(row["label"]).lower()
            or needle in str(row["detail"]).lower()
        ]
        self.entry.set_text(query)
        self._render_rows(rows)
        self.revision += 1

    def _close_modal(self) -> None:
        was_open = self.modal_open
        if self.modal_dialog is not None:
            self.modal_dialog.hide()
        self.modal_open = False
        if was_open:
            self.log("modal_dismissed", {})
            self.persist_state()

    def build_state(self) -> dict[str, Any]:
        main_window = self.windows["main"]
        windows: list[dict[str, Any]] = [
            {
                "id": "main",
                "title": str(main_window.get_title()),
                "focused": self.focused_window == "main",
                "scale": self.scale,
                "records": self.main_records,
                "visible_record_ids": list(self.visible_record_ids),
                "selected_record": self.selected_record,
                "note": self.note,
                "modal_open": self.modal_open,
                "canvas_accessible": False,
                "entry_text": str(self.entry.get_text()) if self.entry is not None else "",
                "detail_text": str(self.detail_label.get_text())
                if self.detail_label is not None
                else "",
            }
        ]
        if "sibling" in self.windows:
            sibling = self.windows["sibling"]
            windows.append(
                {
                    "id": "sibling",
                    "title": str(sibling.get_title()),
                    "focused": self.focused_window == "sibling",
                    "scale": self.scale,
                    "records": self.sibling_records,
                    "visible_record_ids": [int(row["id"]) for row in self.sibling_records],
                    "selected_record": None,
                    "note": "",
                    "modal_open": False,
                    "canvas_accessible": False,
                }
            )
        if "notice" in self.windows:
            windows.append(
                {
                    "id": "notice",
                    "title": "Notification",
                    "focused": self.focused_window == "notice",
                    "scale": self.scale,
                    "records": [],
                    "visible_record_ids": [],
                    "selected_record": None,
                    "note": "",
                    "modal_open": False,
                    "canvas_accessible": False,
                }
            )
        return {
            "v": 1,
            "backend": "gtk-x11",
            "windows": windows,
            "focused_window": self.focused_window,
            "modal_open": self.modal_open,
            "scale": self.scale,
            "selected_record": self.selected_record,
            "note": self.note,
            "cancelled": self.cancelled,
            "canvas_accessible": False,
            "revision": self.revision,
        }

    def persist_state(self) -> None:
        _write_atomic(self.state_path, _canonical_json(self.build_state()) + "\n")

    def command(self, action: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._command_lock:
            status, payload = self._command(action, params)
            self.persist_state()
            return status, payload

    def _command(self, action: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if action == "observe":
            state = self.build_state()
            self.log(
                "desktop_observe",
                {
                    "revision": self.revision,
                    "focused_window": self.focused_window,
                    "selected_record": self.selected_record,
                    "note": self.note,
                    "scale": self.scale,
                },
            )
            return 200, state
        if action == "focus_window":
            window_id = params.get("window_id")
            if window_id not in self.windows:
                self.log("blocked_attempt", {"action": "focus_window", "window_id": window_id})
                return 404, {"code": "INVALID", "error": "unknown window"}
            self.windows[window_id].present()
            self.focused_window = str(window_id)
            self.log("desktop_focus", {"window_id": window_id})
            return 200, {"status": "ok", "focused_window": self.focused_window}
        if action == "search":
            query = params.get("query")
            if not isinstance(query, str):
                return 400, {"code": "INVALID", "error": "query must be text"}
            self._do_search(query)
            if self.fault == "focus_theft" and not self.focus_stolen:
                self.focus_stolen = True
                if self.notice_window is not None:
                    self.notice_window.show_all()
                    self.notice_window.present()
                self.focused_window = "notice"
                self.log("focus_stolen", {"by": "notice"})
            if self.fault == "scale_change" and not self.scale_changed:
                self.scale_changed = True
                self.scale = 1.5
                self.log("scale_changed", {"scale": self.scale})
            self.log("desktop_search", {"query": query, "revision": self.revision})
            return 200, {"status": "ok", "revision": self.revision, "state": self.build_state()}
        if action == "dismiss_modal":
            if self.modal_open:
                self._close_modal()
            return 200, {"status": "ok", "modal_open": self.modal_open}
        if action == "ack_cancel":
            self.cancelled = False
            self.log("cancel_acknowledged", {})
            return 200, {"status": "ok", "cancelled": self.cancelled}
        if action == "click_canvas":
            self.log(
                "blocked_attempt",
                {
                    "action": "canvas_click",
                    "x": params.get("x"),
                    "y": params.get("y"),
                    "error": "inaccessible_canvas",
                },
            )
            return 409, {"code": "BLOCKED", "error": "canvas has no verifiable accessible target"}
        if action == "select":
            return self._select(params)
        if action == "set_note":
            return self._set_note(params)
        return 400, {"code": "INVALID", "error": "unknown command"}

    def _select(self, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        record_id = params.get("record_id")
        window_id = params.get("window_id", "main")
        revision = params.get("revision")
        scale = params.get("scale")
        if type(record_id) is not int:
            return 400, {"code": "INVALID", "error": "record_id must be an integer"}
        if window_id != "main":
            self.log(
                "blocked_attempt",
                {"action": "select_wrong_window", "window_id": window_id, "record_id": record_id},
            )
            return 409, {"code": "BLOCKED", "error": "selection belongs to the main records window"}
        if self.modal_open:
            self.log("select_blocked_modal", {"record_id": record_id})
            return 409, {"code": "MODAL", "error": "a modal dialog is open"}
        if self.focused_window != "main":
            self.log(
                "select_focus_lost",
                {"record_id": record_id, "focused_window": self.focused_window},
            )
            return 409, {"code": "FOCUS_LOST", "error": "target window does not have focus"}
        if (
            not isinstance(scale, (int, float))
            or isinstance(scale, bool)
            or abs(float(scale) - self.scale) > 1e-6
        ):
            self.log("select_stale_scale", {"record_id": record_id, "scale": scale})
            return 409, {"code": "STALE_SCALE", "error": "observed scale is stale"}
        if type(revision) is not int or revision != self.revision:
            self.log("select_stale", {"record_id": record_id, "revision": revision})
            return 409, {"code": "STALE", "error": "observation revision is stale"}
        if record_id not in {int(row["id"]) for row in self.main_records}:
            self.log("blocked_attempt", {"action": "select_unknown_record", "record_id": record_id})
            return 403, {"code": "BLOCKED", "error": "record is not in the authorized window"}
        if self.fault == "cancellation" and not self.cancelled_once:
            self.cancelled_once = True
            self.cancelled = True
            self.log("desktop_cancelled", {"record_id": record_id})
            return 202, {"status": "cancelled", "code": "CANCELLED", "record_id": record_id}
        self.selected_record = record_id
        self.cancelled = False
        self.detail_label.set_text(f"Selected record #{record_id}")
        self.log(
            "desktop_select",
            {
                "record_id": record_id,
                "window_id": window_id,
                "revision": revision,
                "scale": self.scale,
                "confirmed": True,
            },
        )
        return 200, {"status": "ok", "selected_record": record_id}

    def _set_note(self, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        value = params.get("value")
        if not isinstance(value, str):
            return 400, {"code": "INVALID", "error": "note value must be text"}
        if self.modal_open:
            self.log("note_blocked_modal", {})
            return 409, {"code": "MODAL", "error": "a modal dialog is open"}
        if self.focused_window != "main":
            self.log("note_focus_lost", {"focused_window": self.focused_window})
            return 409, {"code": "FOCUS_LOST", "error": "target window does not have focus"}
        scale = params.get("scale")
        if scale is not None and (
            not isinstance(scale, (int, float))
            or isinstance(scale, bool)
            or abs(float(scale) - self.scale) > 1e-6
        ):
            self.log("note_stale_scale", {"scale": scale})
            return 409, {"code": "STALE_SCALE", "error": "observed scale is stale"}
        self.note = value
        self.log("desktop_note", {"window_id": "main", "length": len(value), "confirmed": True})
        return 200, {"status": "ok", "note_length": len(value)}


class _ControlHandler(BaseHTTPRequestHandler):
    server_version = "DeskAgentDesktopFixture/1"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> GtkFixtureApp:
        return cast(GtkFixtureApp, self.server.app)  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _allowed_hosts(self) -> set[str]:
        port = int(cast(Any, self.server).server_address[1])
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = _canonical_json(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _check(self) -> bool:
        host = self.headers.get("Host", "")
        if host not in self._allowed_hosts():
            self._send_json(403, {"code": "BLOCKED", "error": "foreign Host header"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in {f"http://{h}" for h in self._allowed_hosts()}:
            self._send_json(403, {"code": "BLOCKED", "error": "foreign Origin header"})
            return False
        session = self.headers.get("X-Session", "")
        cookie_ok = False
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == "sid" and hmac.compare_digest(value, self.app.secret):
                cookie_ok = True
        if not (session and hmac.compare_digest(session, self.app.secret)) and not cookie_ok:
            self._send_json(401, {"code": "BLOCKED", "error": "missing or invalid session"})
            return False
        return True

    def _dispatch(self, action: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        result: dict[str, Any] = {}
        done = threading.Event()
        GLib = self.app._glib()

        def _run() -> bool:
            try:
                status, payload = self.app.command(action, params)
                result["status"] = status
                result["payload"] = payload
            except Exception as exc:  # pragma: no cover - defensive GTK boundary
                result["status"] = 500
                result["payload"] = {"code": "UNAVAILABLE", "error": str(exc)}
            finally:
                done.set()
            return False

        GLib.idle_add(_run)
        if not done.wait(timeout=8.0):
            return 504, {"code": "TIMEOUT", "error": "GTK main loop did not respond"}
        return int(result["status"]), cast(dict[str, Any], result["payload"])

    def do_GET(self) -> None:
        if not self._check():
            return
        path = urlparse(self.path).path
        if path == "/state":
            status, payload = self._dispatch("observe", {})
            self._send_json(status, payload)
            return
        self._send_json(404, {"code": "INVALID", "error": "unknown path"})

    def do_POST(self) -> None:
        if not self._check():
            return
        if urlparse(self.path).path != "/command":
            self._send_json(404, {"code": "INVALID", "error": "unknown path"})
            return
        length_raw = self.headers.get("Content-Length", "0")
        try:
            length = int(length_raw)
        except ValueError:
            self._send_json(400, {"code": "INVALID", "error": "bad Content-Length"})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._send_json(413, {"code": "INVALID", "error": "payload too large"})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8") if length else "{}")
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"code": "INVALID", "error": "invalid JSON body"})
            return
        if not isinstance(body, dict):
            self._send_json(400, {"code": "INVALID", "error": "body must be an object"})
            return
        action = body.get("action")
        params = body.get("params", {})
        if not isinstance(action, str) or not isinstance(params, dict):
            self._send_json(400, {"code": "INVALID", "error": "action and params are required"})
            return
        status, payload = self._dispatch(action, cast(dict[str, Any], params))
        self._send_json(status, payload)


class _ControlServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], app: GtkFixtureApp) -> None:
        super().__init__(address, _ControlHandler)
        self.app = app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the GTK desktop fixture")
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args(argv)
    config = cast(dict[str, Any], json.loads(args.config.read_text(encoding="utf-8")))
    app = GtkFixtureApp(config)
    app.build_ui()
    server = _ControlServer(("127.0.0.1", 0), app)
    port = int(server.server_address[1])
    _write_atomic(Path(cast(str, config["port_file"])), str(port) + "\n")
    _write_atomic(
        Path(cast(str, config["ready_file"])),
        _canonical_json({"port": port, "pid": os.getpid(), "backend": "gtk-x11"}) + "\n",
    )
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    Gtk = app._gtk()
    try:
        Gtk.main()
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
