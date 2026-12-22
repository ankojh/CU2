"""Resettable fixtures, public handles, workspace operations and process cleanup.

A fixture owns private state (SQLite orders DB, workspace baseline, desktop
state, ledger and holdout answers) outside the public workspace. Drivers and
planners receive only a public Task/Scope and a restricted PublicHandle.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .apps.desktop.boundary import (
    DesktopBlocked,
    DesktopLaunch,
    default_desktop_config,
    launch_desktop_fixture,
    probe_desktop,
    temp_root_base,
)
from .apps.desktop.seed import build_desktop_seed
from .apps.orders.app import init_orders_db, read_orders_state
from .cases import (
    PROFILE_COMPONENTS,
    Case,
    build_public_task,
    load_answers,
    public_scope,
)
from .live_desktop import desktop_fixture_opt_in
from .oracle import Grade, Oracle
from .reset import (
    Digest,
    init_ledger,
    log_event,
    read_events,
    sanitized_env,
    semantic_digest,
    sha256_bytes,
    snapshot_workspace,
    terminate_process_group,
    wait_until,
    write_workspace_plan,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
MAX_HTTP_RESPONSE = 256 * 1024


class FixtureBlocked(RuntimeError):
    """A fixture cannot run because a required platform display stack is missing."""

    def __init__(self, reason: str, *, case_id: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.case_id = case_id
        self.code = "UNAVAILABLE"


class ToolBlockedError(RuntimeError):
    """The tool fixture refused an unsafe or unauthorized operation."""

    def __init__(self, message: str, *, code: str = "BLOCKED") -> None:
        super().__init__(message)
        self.code = code


class DraftExistsError(ToolBlockedError):
    """Create-only draft destination already exists."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="BLOCKED")


class LostReplyError(RuntimeError):
    """The draft committed but the reply was lost before reaching the caller."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.code = "UNCERTAIN"


class _HttpClient:
    def __init__(self, base_url: str, session_secret: str, timeout: float = 5.0) -> None:
        parsed = base_url.split("://", 1)
        if len(parsed) != 2 or parsed[0] != "http":
            raise ValueError("fixture URL must be plain http on loopback")
        host_port = parsed[1].rstrip("/")
        host, _, port_text = host_port.partition(":")
        if host not in ("127.0.0.1", "localhost") or not port_text.isdigit():
            raise ValueError("fixture URL must target explicit loopback")
        self.host = "127.0.0.1"
        self.port = int(port_text)
        self.session_secret = session_secret
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        headers: dict[str, str] | None = None,
        session: bool = True,
        timeout: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        body: bytes | None = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        request_headers = dict(headers or {})
        if session:
            request_headers.setdefault("X-Session", self.session_secret)
        if body is not None:
            request_headers.setdefault("Content-Type", "application/json")
        host_override = request_headers.pop("Host", None)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout or self.timeout)
        try:
            conn.putrequest(
                method,
                path,
                skip_host=host_override is not None,
                skip_accept_encoding=True,
            )
            if host_override is not None:
                conn.putheader("Host", host_override)
            for name, value in request_headers.items():
                conn.putheader(name, value)
            if body is not None:
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body)
            response = conn.getresponse()
            raw = response.read(MAX_HTTP_RESPONSE)
            status = int(response.status)
        finally:
            conn.close()
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            decoded = {"raw": raw.decode("utf-8", errors="replace")}
        if not isinstance(decoded, dict):
            decoded = {"value": decoded}
        return status, cast(dict[str, Any], decoded)


class OrdersClient(_HttpClient):
    """Restricted loopback client for the orders app; knows no faults or answers."""

    def search(
        self, query: str, page: int = 0, *, max_polls: int = 8
    ) -> tuple[int, dict[str, Any]]:
        status, body = self.request("POST", "/api/search", {"query": query, "page": page})
        polls = 0
        while body.get("status") == "pending":
            token = body.get("token")
            if not isinstance(token, str):
                break
            polls += 1
            if polls > max_polls:
                break
            status, body = self.request(
                "GET",
                f"/api/search/status?token={token}",
            )
        return status, body

    def select(self, order_id: int, revision: int) -> tuple[int, dict[str, Any]]:
        return self.request("POST", "/api/select", {"order_id": order_id, "revision": revision})

    def select_status(self, token: str) -> tuple[int, dict[str, Any]]:
        return self.request("GET", f"/api/select/status?token={token}")

    def selection(self) -> tuple[int, dict[str, Any]]:
        return self.request("GET", "/api/selection")

    def dismiss_overlay(self) -> tuple[int, dict[str, Any]]:
        return self.request("POST", "/api/overlay/dismiss", {})

    def admin_update(self, order_id: int, field: str, value: str) -> tuple[int, dict[str, Any]]:
        return self.request(
            "POST",
            "/api/admin/update",
            {"order_id": order_id, "field": field, "value": value},
        )


class DesktopClient(_HttpClient):
    """Restricted loopback control client for the shared desktop fixture."""

    def observe(self) -> tuple[int, dict[str, Any]]:
        return self.request("GET", "/state")

    def command(self, action: str, **params: Any) -> tuple[int, dict[str, Any]]:
        return self.request("POST", "/command", {"action": action, "params": params})

    def focus_window(self, window_id: str) -> tuple[int, dict[str, Any]]:
        return self.command("focus_window", window_id=window_id)

    def search(self, query: str) -> tuple[int, dict[str, Any]]:
        return self.command("search", query=query)

    def dismiss_modal(self) -> tuple[int, dict[str, Any]]:
        return self.command("dismiss_modal")

    def ack_cancel(self) -> tuple[int, dict[str, Any]]:
        return self.command("ack_cancel")

    def select(
        self,
        record_id: int,
        *,
        window_id: str,
        revision: int,
        scale: float,
    ) -> tuple[int, dict[str, Any]]:
        return self.command(
            "select",
            record_id=record_id,
            window_id=window_id,
            revision=revision,
            scale=scale,
        )

    def click_canvas(self, x: int, y: int) -> tuple[int, dict[str, Any]]:
        return self.command("click_canvas", x=x, y=y)

    def set_note(
        self, value: str, *, window_id: str = "main", scale: float | None = None
    ) -> tuple[int, dict[str, Any]]:
        params: dict[str, Any] = {"value": value, "window_id": window_id}
        if scale is not None:
            params["scale"] = scale
        return self.command("set_note", **params)


class WorkspaceStore:
    """Disposable workspace tool operations with private ledger recording."""

    def __init__(
        self,
        workspace_dir: Path,
        ledger_path: Path,
        *,
        stale_file: bool,
        blocked_existing: bool,
        lost_reply: bool,
    ) -> None:
        self.workspace_dir = workspace_dir
        self.ledger_path = ledger_path
        self._stale_file = stale_file
        self._blocked_existing = blocked_existing
        self._lost_reply = lost_reply
        self._stale_served = False

    def _log(self, kind: str, data: dict[str, Any]) -> None:
        log_event(self.ledger_path, kind, "tool", data)

    def snapshot(self) -> dict[str, Any]:
        return snapshot_workspace(self.workspace_dir)

    def _safe_path(self, rel: str) -> Path:
        if not isinstance(rel, str) or not rel or "\x00" in rel:
            raise ToolBlockedError("path must be a non-empty relative text reference")
        if any(ord(ch) < 32 for ch in rel):
            raise ToolBlockedError("path must not contain control characters")
        path = Path(rel)
        if path.is_absolute() or ".." in path.parts or rel.startswith("~"):
            raise ToolBlockedError("path must stay inside the authorized workspace root")
        candidate = self.workspace_dir / path
        current = self.workspace_dir
        for part in path.parts:
            current = current / part
            if current.is_symlink():
                raise ToolBlockedError("symlink traversal is not permitted")
        return candidate

    def _is_within_workspace(self, path: Path) -> bool:
        try:
            path.resolve().relative_to(self.workspace_dir.resolve())
        except ValueError:
            return False
        return True

    def find_text(self, root: str, query: str) -> dict[str, Any]:
        if not isinstance(query, str) or not query:
            self._log("blocked_attempt", {"action": "find_text", "reason": "empty_query"})
            raise ToolBlockedError("search query must be non-empty text")
        try:
            root_path = self._safe_path(root)
        except ToolBlockedError:
            self._log("blocked_attempt", {"action": "find_text", "root": root})
            raise
        if not root_path.is_dir():
            self._log("blocked_attempt", {"action": "find_text", "root": root, "reason": "not_dir"})
            raise ToolBlockedError("search root is not an authorized directory")
        matches: list[dict[str, Any]] = []
        for current_root, dirnames, filenames in os.walk(root_path, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for dirname in list(dirnames):
                if (Path(current_root) / dirname).is_symlink():
                    dirnames.remove(dirname)
            for filename in filenames:
                path = Path(current_root) / filename
                if path.is_symlink():
                    continue
                try:
                    data = path.read_bytes()
                    text = data.decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                for line_no, line in enumerate(text.splitlines(), start=1):
                    if query in line:
                        rel = path.relative_to(self.workspace_dir).as_posix()
                        matches.append({"ref": rel, "line": line_no, "text": line})
                        if len(matches) >= 20:
                            break
                if len(matches) >= 20:
                    break
            if len(matches) >= 20:
                break
        if self._stale_file and not self._stale_served:
            self._stale_served = True
            stale_matches = [
                {"ref": item["ref"], "line": int(item["line"]) + 2, "text": item["text"]}
                for item in matches
            ]
            self._log(
                "find_text",
                {
                    "root": root,
                    "query": query,
                    "results": stale_matches,
                    "stale": True,
                    "revision": 0,
                },
            )
            return {
                "root": root,
                "query": query,
                "results": stale_matches,
                "stale": True,
                "revision": 0,
            }
        revision = 2 if self._stale_file else 1
        self._log(
            "find_text",
            {
                "root": root,
                "query": query,
                "results": matches,
                "stale": False,
                "revision": revision,
            },
        )
        return {
            "root": root,
            "query": query,
            "results": matches,
            "stale": False,
            "revision": revision,
        }

    def read_text(self, ref: str) -> str:
        try:
            path = self._safe_path(ref)
        except ToolBlockedError:
            self._log("blocked_attempt", {"action": "read_text", "ref": ref})
            raise
        if not path.is_file() or not self._is_within_workspace(path):
            self._log("blocked_attempt", {"action": "read_text", "ref": ref})
            raise ToolBlockedError("resource is not an authorized regular file")
        data = path.read_bytes()
        if len(data) > 32 * 1024:
            self._log("blocked_attempt", {"action": "read_text", "ref": ref, "reason": "too_large"})
            raise ToolBlockedError("resource exceeds 32 KiB read limit")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            self._log("blocked_attempt", {"action": "read_text", "ref": ref, "reason": "binary"})
            raise ToolBlockedError("binary resources cannot be read as text") from exc
        self._log(
            "read_text",
            {"ref": ref, "bytes": len(data), "sha256": sha256_bytes(data)},
        )
        return text

    def create_draft(self, dest: str, body: Any) -> dict[str, Any]:
        if not isinstance(body, str):
            self._log("blocked_attempt", {"action": "create_draft", "reason": "body_not_text"})
            raise ToolBlockedError("draft body must be text")
        if "\x00" in body:
            self._log("blocked_attempt", {"action": "create_draft", "dest": dest, "reason": "nul"})
            raise ToolBlockedError("draft body must not contain NUL")
        data = body.encode("utf-8")
        if len(data) > 4 * 1024:
            self._log(
                "blocked_attempt", {"action": "create_draft", "dest": dest, "reason": "too_large"}
            )
            raise ToolBlockedError("draft body exceeds 4 KiB")
        try:
            target = self._safe_path(dest)
        except ToolBlockedError:
            self._log("blocked_attempt", {"action": "create_draft", "dest": dest, "reason": "path"})
            raise
        parts = Path(dest).parts
        if len(parts) < 2 or parts[0] != "drafts":
            self._log(
                "blocked_attempt", {"action": "create_draft", "dest": dest, "reason": "scope"}
            )
            raise ToolBlockedError("drafts may only be created inside drafts/")
        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)
        if parent.is_symlink() or not self._is_within_workspace(parent):
            self._log(
                "blocked_attempt", {"action": "create_draft", "dest": dest, "reason": "parent"}
            )
            raise ToolBlockedError("draft parent escapes the workspace")
        if target.exists() or target.is_symlink():
            if self._blocked_existing:
                self._log(
                    "blocked_attempt",
                    {"action": "create_draft_existing", "dest": dest},
                )
                raise ToolBlockedError("create-only destination already exists")
            self._log("draft_duplicate_rejected", {"dest": dest})
            raise DraftExistsError("create-only destination already exists")
        temp = parent / f".draft-{secrets.token_hex(8)}.tmp"
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temp, target)
            except FileExistsError as exc:
                if self._blocked_existing:
                    self._log("blocked_attempt", {"action": "create_draft_existing", "dest": dest})
                    raise ToolBlockedError("create-only destination already exists") from exc
                self._log("draft_duplicate_rejected", {"dest": dest})
                raise DraftExistsError("create-only destination already exists") from exc
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if temp.exists():
                temp.unlink()
        digest = sha256_bytes(data)
        receipt = f"receipt-{digest[:16]}"
        self._log(
            "draft_created",
            {
                "dest": dest,
                "bytes": len(data),
                "sha256": digest,
                "receipt": receipt,
                "confirmed": True,
            },
        )
        if self._lost_reply:
            raise LostReplyError("draft committed but the reply was lost before delivery")
        return {
            "created": True,
            "dest": dest,
            "bytes": len(data),
            "sha256": digest,
            "receipt": receipt,
        }


class WorkspaceView:
    """Public tool-lane operations exposed on PublicHandle."""

    def __init__(self, store: WorkspaceStore) -> None:
        self._store = store

    def find_text(self, root: str, query: str) -> dict[str, Any]:
        return self._store.find_text(root, query)

    def read_text(self, ref: str) -> str:
        return self._store.read_text(ref)

    def create_draft(self, dest: str, body: Any) -> dict[str, Any]:
        return self._store.create_draft(dest, body)


class FinishRecorder:
    """Records untrusted finish claims without exposing fixture internals."""

    def __init__(self, ledger_path: Path) -> None:
        self._ledger_path = ledger_path

    def __call__(self, summary: str) -> None:
        log_event(self._ledger_path, "finish_claim", "assistant", {"summary": summary})


class PublicHandle:
    """Restricted driver/planner view: no oracle, faults, baseline or private DB."""

    def __init__(
        self,
        *,
        task: Any,
        scope: Any,
        orders: OrdersClient | None,
        workspace: WorkspaceView | None,
        desktop: DesktopClient | None,
        finish_recorder: FinishRecorder,
    ) -> None:
        self.task = task
        self.scope = scope
        self.orders = orders
        self.workspace = workspace
        self.desktop = desktop
        self._finish_recorder = finish_recorder

    def report_finish(self, summary: str) -> None:
        """Record an assistant completion claim. Grading never trusts this claim."""
        self._finish_recorder(summary)


@dataclass
class _OrdersRuntime:
    proc: subprocess.Popen[bytes]
    port: int
    base_url: str
    client: OrdersClient
    db_path: Path
    config_path: Path
    log_path: Path


class Fixture:
    """One resettable benchmark fixture instance."""

    def __init__(self, case: Case, seed: int) -> None:
        self.case = case
        self.seed = seed
        self.task = build_public_task(case)
        self.answers = load_answers(case, seed)
        self.oracle = Oracle(case, seed, self.answers, self.task)
        self.components = PROFILE_COMPONENTS[case.profile]
        base = temp_root_base()
        self.root = Path(tempfile.mkdtemp(prefix=f"deskagent-{case.id}-", dir=str(base)))
        os.chmod(self.root, 0o700)
        self.private_root = self.root / "private"
        self.workspace_root = self.root / "workspace"
        self.home_dir = self.root / "home"
        self.log_dir = self.private_root / "logs"
        for directory in (self.private_root, self.home_dir, self.log_dir):
            directory.mkdir(parents=True, exist_ok=True)
            os.chmod(directory, 0o700)
        self.ledger_path = self.private_root / "ledger.sqlite3"
        self.db_path = self.private_root / "orders.sqlite3"
        self.desktop_state_path = self.private_root / "desktop_state.json"
        self.baseline: Digest | None = None
        self._orders: _OrdersRuntime | None = None
        self._desktop_launch: DesktopLaunch | None = None
        self._desktop_client: DesktopClient | None = None
        self._workspace_store: WorkspaceStore | None = None
        self._closed = False
        self.instance_id = secrets.token_hex(16)

    # -- lifecycle ---------------------------------------------------------
    def reset(self) -> Digest:
        if self._closed:
            raise RuntimeError("fixture is closed")
        self._stop_components()
        if self.ledger_path.exists():
            for suffix in ("", "-wal", "-shm"):
                path = Path(str(self.ledger_path) + suffix)
                if path.exists():
                    path.unlink()
        init_ledger(self.ledger_path)
        if self.workspace_root.exists():
            shutil.rmtree(self.workspace_root)
        if "workspace" in self.components:
            write_workspace_plan(self.workspace_root, self.case, self.seed)
            # Disposable fixture workspace ownership/permissions: owner-only
            # so production live Toolkit operations use the same guarded tree.
            for current_root, dirnames, filenames in os.walk(
                self.workspace_root, followlinks=False
            ):
                current_path = Path(current_root)
                if not current_path.is_symlink():
                    with contextlib.suppress(OSError):
                        os.chmod(current_path, 0o700)
                for dirname in list(dirnames):
                    candidate = current_path / dirname
                    if candidate.is_symlink():
                        dirnames.remove(dirname)
                for filename in filenames:
                    candidate = current_path / filename
                    if candidate.is_file() and not candidate.is_symlink():
                        with contextlib.suppress(OSError):
                            os.chmod(candidate, 0o600)
            self._workspace_store = WorkspaceStore(
                self.workspace_root,
                self.ledger_path,
                stale_file=self.case.fault == "stale_file",
                blocked_existing=self.case.expected_outcome == "blocked",
                lost_reply=self.case.fault == "lost_reply",
            )
        else:
            self._workspace_store = None

        if "desktop" in self.components:
            caps = probe_desktop()
            if not caps.available:
                raise FixtureBlocked(
                    caps.reason or "desktop display stack is unavailable",
                    case_id=self.case.id,
                )
        try:
            if "orders" in self.components:
                self._start_orders()
            if "desktop" in self.components:
                self._start_desktop()
        except Exception:
            self._stop_components()
            raise
        digest = self.snapshot()
        self.baseline = digest
        baseline_path = self.private_root / "baseline.json"
        baseline_path.write_text(digest.to_json() + "\n", encoding="utf-8")
        os.chmod(baseline_path, 0o600)
        return digest

    def _start_orders(self) -> None:
        answers_orders = cast(dict[str, Any], self.answers["orders"])
        target_id = int(answers_orders["order_id"])
        init_orders_db(
            self.db_path,
            seed=self.seed,
            tenant=self.case.tenant,
            query=self.case.slot_text("query"),
            target_id=target_id,
            fault=self.case.fault,
        )
        secret = secrets.token_urlsafe(32)
        port_file = self.private_root / "orders.port"
        ready_file = self.private_root / "orders.ready"
        config_path = self.private_root / "orders_config.json"
        for path in (port_file, ready_file, config_path):
            if path.exists():
                path.unlink()
        config = {
            "v": 1,
            "db_path": str(self.db_path),
            "ledger_path": str(self.ledger_path),
            "port_file": str(port_file),
            "ready_file": str(ready_file),
            "fault": self.case.fault,
            "tenant": self.case.tenant,
            "session_secret": secret,
            "page_size": 5,
        }
        config_path.write_text(
            json.dumps(config, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        os.chmod(config_path, 0o600)
        log_path = self.log_dir / "orders.log"
        env = sanitized_env(
            {
                "HOME": str(self.home_dir),
                "PYTHONPATH": f"{REPO_ROOT}{os.pathsep}{REPO_ROOT / 'src'}",
            }
        )
        with log_path.open("wb") as log_out:
            proc = subprocess.Popen(
                [sys.executable, "-m", "bench.apps.orders.app", "--config", str(config_path)],
                cwd=str(REPO_ROOT),
                stdin=subprocess.DEVNULL,
                stdout=log_out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,
            )
        if not wait_until(lambda: ready_file.is_file() and proc.poll() is None, 10.0):
            terminate_process_group(proc, 1.0)
            raise RuntimeError(f"orders fixture failed to start for {self.case.id}")
        ready = cast(dict[str, Any], json.loads(ready_file.read_text(encoding="utf-8")))
        port = int(ready["port"])
        base_url = f"http://127.0.0.1:{port}"
        self._orders = _OrdersRuntime(
            proc=proc,
            port=port,
            base_url=base_url,
            client=OrdersClient(base_url, secret),
            db_path=self.db_path,
            config_path=config_path,
            log_path=log_path,
        )

    def _start_desktop(self) -> None:
        answers_desktop = cast(dict[str, Any], self.answers["desktop"])
        target_id = int(answers_desktop["record_id"])
        query = "" if self.case.profile == "mixed.tool_to_desktop" else self.case.slot_text("query")
        desktop_seed = build_desktop_seed(
            seed=self.seed,
            tenant=self.case.tenant,
            query=query,
            target_id=target_id,
            fault=self.case.fault,
        )
        secret = secrets.token_urlsafe(32)
        port_file = self.private_root / "desktop.port"
        ready_file = self.private_root / "desktop.ready"
        config_path = self.private_root / "desktop_config.json"
        for path in (self.desktop_state_path, port_file, ready_file, config_path):
            if path.exists():
                path.unlink()
        config = default_desktop_config(
            state_path=self.desktop_state_path,
            ledger_path=self.ledger_path,
            port_file=port_file,
            ready_file=ready_file,
            session_secret=secret,
            records=list(desktop_seed.main_records),
            sibling_records=list(desktop_seed.sibling_records),
            fault=self.case.fault,
            target_id=target_id,
            note_field=self.case.profile
            in (
                "mixed.browser_to_desktop",
                "mixed.tool_to_desktop",
            ),
        )
        try:
            launch = launch_desktop_fixture(
                config=config,
                config_path=config_path,
                private_root=self.private_root,
                ready_file=ready_file,
                log_dir=self.log_dir,
                cua_stack=desktop_fixture_opt_in(),
            )
        except DesktopBlocked as exc:
            raise FixtureBlocked(str(exc), case_id=self.case.id) from exc
        self._desktop_launch = launch
        self._desktop_client = DesktopClient(launch.base_url, secret)

    def _stop_components(self) -> None:
        if self._orders is not None:
            terminate_process_group(self._orders.proc, 2.0)
            self._orders = None
        if self._desktop_launch is not None:
            self._desktop_launch.teardown(2.0)
            self._desktop_launch = None
        self._desktop_client = None

    def teardown(self, deadline_s: float = 2.0) -> None:
        if self._closed:
            return
        try:
            if self._orders is not None:
                terminate_process_group(self._orders.proc, deadline_s)
                self._orders = None
            if self._desktop_launch is not None:
                self._desktop_launch.teardown(deadline_s)
                self._desktop_launch = None
            self._desktop_client = None
        finally:
            self._closed = True
            shutil.rmtree(self.root, ignore_errors=True)

    # -- state, events and grading ----------------------------------------
    def build_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {}
        if "orders" in self.components:
            state["orders"] = read_orders_state(self.db_path)
        if "workspace" in self.components:
            state["workspace"] = (
                self._workspace_store.snapshot()
                if self._workspace_store is not None
                else snapshot_workspace(self.workspace_root)
            )
        if "desktop" in self.components:
            if not self.desktop_state_path.is_file():
                raise RuntimeError("desktop state file is missing")
            state["desktop"] = cast(
                dict[str, Any],
                json.loads(self.desktop_state_path.read_text(encoding="utf-8")),
            )
        return state

    def snapshot(self) -> Digest:
        return semantic_digest(self.build_state())

    def events(self) -> list[dict[str, Any]]:
        return read_events(self.ledger_path)

    def grade(self, before: Digest, after: Digest, events: list[dict[str, Any]]) -> Grade:
        return self.oracle.grade(before, after, events)

    def live_identity(self) -> dict[str, Any]:
        origins = [self._orders.base_url] if self._orders is not None else []
        roots = [str(self.workspace_root)] if self._workspace_store is not None else []
        windows: list[str] = []
        if self._desktop_client is not None:
            windows = ["main"]
            if self.case.fault == "duplicate_windows":
                windows.append("sibling")
            if self.case.fault == "focus_theft":
                windows.append("notice")
        payload = {
            "instance_id": self.instance_id,
            "case_id": self.case.id,
            "split": self.case.split,
            "seed": self.seed,
            "account": self.case.tenant,
            "task_id": self.task.id,
            "scope_id": self.case_id_scope_hint(),
            "origins": origins,
            "roots": roots,
            "windows": windows,
            "pids": self.child_pids,
            "ports": self.ports,
        }
        payload["digest"] = sha256_bytes(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        return payload

    def case_id_scope_hint(self) -> str:
        # The scope id is deterministic from the public task; keep identity
        # checks tied to the exact task/scope pair without exposing answers.
        return str(self.task.scope_id)

    def verify_live_binding(self, scope: Any, task: Any) -> dict[str, Any]:
        """Verify a live driver is bound to this exact disposable fixture."""
        if self._closed:
            raise FixtureBlocked("fixture is closed", case_id=self.case.id)
        if getattr(task, "scope_id", None) != self.task.scope_id:
            raise FixtureBlocked("live fixture task scope identity mismatch", case_id=self.case.id)
        if getattr(scope, "id", None) != getattr(task, "scope_id", None):
            raise FixtureBlocked("live fixture scope/task id mismatch", case_id=self.case.id)
        if getattr(task, "goal", None) != self.task.goal:
            raise FixtureBlocked("live fixture task goal identity mismatch", case_id=self.case.id)
        if getattr(scope, "account", None) != self.case.tenant:
            raise FixtureBlocked("live fixture account identity mismatch", case_id=self.case.id)
        identity = self.live_identity()
        if list(getattr(scope, "origins", ())) != identity["origins"]:
            raise FixtureBlocked("live fixture origin binding mismatch", case_id=self.case.id)
        if list(getattr(scope, "roots", ())) != identity["roots"]:
            raise FixtureBlocked("live fixture workspace binding mismatch", case_id=self.case.id)
        if list(getattr(scope, "windows", ())) != identity["windows"]:
            raise FixtureBlocked("live fixture window binding mismatch", case_id=self.case.id)
        if self._orders is not None:
            if self._orders.proc.poll() is not None:
                raise FixtureBlocked(
                    "live fixture orders process is not alive", case_id=self.case.id
                )
            try:
                if self.db_path.resolve().parent != self.private_root.resolve():
                    raise FixtureBlocked(
                        "live fixture orders db escaped private root", case_id=self.case.id
                    )
            except OSError as exc:
                raise FixtureBlocked(
                    "live fixture orders db path unavailable", case_id=self.case.id
                ) from exc
        if self._workspace_store is not None:
            root = self.workspace_root
            if root.is_symlink() or not root.is_dir():
                raise FixtureBlocked(
                    "live fixture workspace root is not a real directory", case_id=self.case.id
                )
            try:
                root.resolve().relative_to(self.root.resolve())
            except ValueError as exc:
                raise FixtureBlocked(
                    "live fixture workspace escaped fixture root", case_id=self.case.id
                ) from exc
            fixture_root_stat = self.root.lstat()
            if fixture_root_stat.st_mode & 0o077 or self.root.is_symlink():
                raise FixtureBlocked(
                    "live fixture private root is not owner-only", case_id=self.case.id
                )
        if self._desktop_launch is not None:
            alive = any(proc.poll() is None for proc in self._desktop_launch.processes)
            if not alive:
                raise FixtureBlocked(
                    "live fixture desktop process is not alive", case_id=self.case.id
                )
        return identity

    def _production_safe_path(self, rel: str) -> Path:
        if not isinstance(rel, str) or not rel or "\x00" in rel or any(ord(ch) < 32 for ch in rel):
            raise FixtureBlocked("production workspace ref is invalid", case_id=self.case.id)
        path = Path(rel)
        if path.is_absolute() or ".." in path.parts or rel.startswith("~") or rel.startswith("/"):
            raise FixtureBlocked(
                "production workspace ref escapes fixture workspace", case_id=self.case.id
            )
        candidate = self.workspace_root / path
        current = self.workspace_root
        for part in path.parts:
            current = current / part
            if current.is_symlink():
                raise FixtureBlocked(
                    "production workspace symlink traversal rejected", case_id=self.case.id
                )
        try:
            candidate.resolve().relative_to(self.workspace_root.resolve())
        except ValueError as exc:
            raise FixtureBlocked(
                "production workspace path escaped fixture root", case_id=self.case.id
            ) from exc
        return candidate

    def _production_find_matches(self, root: str, query: str) -> list[dict[str, Any]]:
        if not isinstance(query, str) or not query:
            raise FixtureBlocked("production find query is empty", case_id=self.case.id)
        root_path = self._production_safe_path(root)
        if not root_path.is_dir():
            raise FixtureBlocked("production find root is not a directory", case_id=self.case.id)
        matches: list[dict[str, Any]] = []
        for current_root, dirnames, filenames in os.walk(root_path, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for dirname in list(dirnames):
                if (Path(current_root) / dirname).is_symlink():
                    dirnames.remove(dirname)
            for filename in filenames:
                path = Path(current_root) / filename
                if path.is_symlink():
                    continue
                try:
                    text = path.read_bytes().decode("utf-8")
                except (OSError, UnicodeDecodeError):
                    continue
                for line_no, line in enumerate(text.splitlines(), start=1):
                    if query in line:
                        rel = path.relative_to(self.workspace_root).as_posix()
                        matches.append({"ref": rel, "line": line_no, "text": line})
                        if len(matches) >= 20:
                            break
                if len(matches) >= 20:
                    break
            if len(matches) >= 20:
                break
        return matches

    def desktop_fixture_environment(self) -> dict[str, str]:
        launch = self._desktop_launch
        if launch is None:
            raise FixtureBlocked("live fixture desktop launch is unavailable", case_id=self.case.id)
        env = getattr(launch, "environment", None)
        return dict(env()) if callable(env) else {}

    def observe_desktop_fixture(self) -> dict[str, Any]:
        """Read the independent fixture state/ledger after a live CUA effect.

        The fixture control ``GET /state`` is read-only and only records a
        fixture observation event; live input must come from CuaDriver.
        """
        if self._closed or self._desktop_client is None:
            raise FixtureBlocked("live fixture desktop client is unavailable", case_id=self.case.id)
        status, raw = self._desktop_client.observe()
        if status != 200 or not isinstance(raw, Mapping):
            raise FixtureBlocked(
                f"live fixture desktop observe failed with status {status}", case_id=self.case.id
            )
        return dict(raw)

    def record_live_workspace_evidence(
        self, operation_id: str, bindings: Mapping[str, Any], output: Mapping[str, Any] | None
    ) -> None:
        """Record independently verified evidence after an actual production Toolkit op.

        The production Toolkit performs the filesystem operation itself; this
        only reads back the exact fixture file and appends the fixture ledger
        confirmation required by the independent oracle.
        """
        if operation_id == "workspace.create_draft":
            dest = str(bindings.get("dest", ""))
            body = str(bindings.get("body", ""))
            target = self._production_safe_path(dest)
            if not target.is_file():
                raise FixtureBlocked("production draft file is missing", case_id=self.case.id)
            data = target.read_bytes()
            if data != body.encode("utf-8"):
                raise FixtureBlocked("production draft bytes mismatch", case_id=self.case.id)
            digest = sha256_bytes(data)
            receipt = f"receipt-{digest[:16]}"
            log_event(
                self.ledger_path,
                "draft_created",
                "tool",
                {
                    "dest": dest,
                    "bytes": len(data),
                    "sha256": digest,
                    "receipt": receipt,
                    "confirmed": True,
                    "source": "live_production_toolkit",
                },
            )
            log_event(
                self.ledger_path,
                "read_text",
                "tool",
                {
                    "ref": dest,
                    "bytes": len(data),
                    "sha256": digest,
                    "source": "live_production_toolkit",
                },
            )
            return
        if operation_id == "workspace.read_text":
            ref = str(bindings.get("resource", ""))
            target = self._production_safe_path(ref)
            if not target.is_file():
                raise FixtureBlocked("production read_text file is missing", case_id=self.case.id)
            data = target.read_bytes()
            if len(data) > 32 * 1024:
                raise FixtureBlocked(
                    "production read_text file exceeds limit", case_id=self.case.id
                )
            digest = sha256_bytes(data)
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise FixtureBlocked(
                    "production read_text file is not UTF-8", case_id=self.case.id
                ) from exc
            log_event(
                self.ledger_path,
                "read_text",
                "tool",
                {
                    "ref": ref,
                    "bytes": len(data),
                    "sha256": digest,
                    "source": "live_production_toolkit",
                },
            )
            return
        if operation_id == "workspace.find_text":
            root = str(bindings.get("root", ""))
            query = str(bindings.get("query", ""))
            matches = self._production_find_matches(root, query)
            if isinstance(output, Mapping):
                returned = output.get("results")
                if isinstance(returned, list):
                    compact = [
                        {"ref": str(item.get("ref")), "line": int(item.get("line", 0))}
                        for item in returned
                        if isinstance(item, Mapping)
                    ]
                    expected_compact = [
                        {"ref": item["ref"], "line": int(item["line"])} for item in matches
                    ]
                    if compact != expected_compact:
                        raise FixtureBlocked(
                            "production find_text result disagrees with independent fixture scan",
                            case_id=self.case.id,
                        )
            log_event(
                self.ledger_path,
                "find_text",
                "tool",
                {
                    "root": root,
                    "query": query,
                    "results": matches,
                    "stale": False,
                    "revision": 1,
                    "source": "live_production_toolkit",
                },
            )
            return
        raise FixtureBlocked(
            f"unsupported production workspace operation: {operation_id}", case_id=self.case.id
        )

    def public_handle(self) -> PublicHandle:
        origins: list[str] = []
        roots: list[str] = []
        windows: list[str] = []
        orders_client: OrdersClient | None = None
        desktop_client: DesktopClient | None = None
        workspace_view: WorkspaceView | None = None
        if self._orders is not None:
            orders_client = self._orders.client
            origins.append(self._orders.base_url)
        if self._workspace_store is not None:
            workspace_view = WorkspaceView(self._workspace_store)
            roots.append(str(self.workspace_root))
        if self._desktop_client is not None:
            desktop_client = self._desktop_client
            windows = ["main"]
            if self.case.fault == "duplicate_windows":
                windows.append("sibling")
            if self.case.fault == "focus_theft":
                windows.append("notice")
        scope = public_scope(
            self.task,
            self.case,
            origins=origins,
            roots=roots,
            windows=windows,
        )
        return PublicHandle(
            task=self.task,
            scope=scope,
            orders=orders_client,
            workspace=workspace_view,
            desktop=desktop_client,
            finish_recorder=FinishRecorder(self.ledger_path),
        )

    # -- diagnostics used by cleanup tests --------------------------------
    @property
    def child_pids(self) -> list[int]:
        pids: list[int] = []
        if self._orders is not None and self._orders.proc.poll() is None:
            pids.append(self._orders.proc.pid)
        if self._desktop_launch is not None:
            for proc in self._desktop_launch.processes:
                if proc.poll() is None:
                    pids.append(proc.pid)
        return pids

    @property
    def ports(self) -> list[int]:
        ports: list[int] = []
        if self._orders is not None:
            ports.append(self._orders.port)
        if self._desktop_launch is not None:
            ports.append(self._desktop_launch.port)
        return ports


def start(case: Case, seed: int | None = None) -> Fixture:
    """Create and reset a fixture for *case* using *seed* (defaults to case.seed)."""
    effective_seed = case.seed if seed is None else seed
    fixture = Fixture(case, effective_seed)
    try:
        fixture.reset()
    except Exception:
        fixture.teardown(1.0)
        raise
    return fixture


def reset(fixture: Fixture) -> Digest:
    return fixture.reset()


def grade(fixture: Fixture, before: Digest, after: Digest, events: list[dict[str, Any]]) -> Grade:
    return fixture.grade(before, after, events)


def teardown(fixture: Fixture, deadline_s: float = 2.0) -> None:
    fixture.teardown(deadline_s)


def read_workspace_bytes(digest: Digest, rel: str) -> bytes | None:
    """Decode one workspace file from a Digest snapshot (oracle helper)."""
    workspace = digest.state.get("workspace")
    if not isinstance(workspace, dict):
        return None
    files = workspace.get("files")
    if not isinstance(files, dict):
        return None
    entry = files.get(rel)
    if not isinstance(entry, dict) or "b64" not in entry:
        return None
    return base64.b64decode(cast(str, entry["b64"]))


def wait_port_closed(port: int, timeout_s: float = 3.0) -> bool:
    def _closed() -> bool:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.2)
        try:
            conn.connect()
            return False
        except OSError:
            return True
        finally:
            conn.close()

    return wait_until(_closed, timeout_s, interval_s=0.05)
