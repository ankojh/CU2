"""Reset, semantic digest, sanitized child environment and private ledger helpers."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .cases import Case, tool_source_text

VOLATILE_KEYS = frozenset(
    {
        "ts",
        "timestamp",
        "time",
        "created_at",
        "updated_at",
        "observed_ns",
        "pid",
        "port",
        "secret",
        "session_secret",
        "xid",
        "started_at",
        "ended_at",
        "window_xid",
    }
)

SENSITIVE_ENV_FRAGMENTS = (
    "SECRET",
    "TOKEN",
    "KEY",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "AUTH",
    "COOKIE",
    "SESSION",
    "AWS_",
    "OPENAI_",
    "ANTHROPIC_",
    "GOOGLE_",
    "GITHUB_",
    "AZURE_",
    "HF_",
    "HUGGING",
    "GEMINI_",
    "VERTEX_",
    "OLLAMA_",
)

ENV_ALLOWLIST = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")


@dataclass(frozen=True)
class Digest:
    """Semantic state snapshot with a stable SHA-256 digest."""

    sha256: str
    state: dict[str, Any]

    def to_json(self) -> str:
        return json.dumps(
            {"sha256": self.sha256, "state": self.state},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def strip_volatile(value: Any) -> Any:
    """Recursively drop timestamp/runtime/secret keys from a state structure."""
    if isinstance(value, dict):
        return {
            str(key): strip_volatile(item)
            for key, item in value.items()
            if str(key) not in VOLATILE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [strip_volatile(item) for item in value]
    if isinstance(value, bytes):
        return {"b64": base64.b64encode(value).decode("ascii")}
    return value


def semantic_digest(state: dict[str, Any]) -> Digest:
    cleaned = strip_volatile(state)
    encoded = _canonical_json(cleaned).encode("utf-8")
    return Digest(sha256=hashlib.sha256(encoded).hexdigest(), state=cleaned)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def sanitized_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Build a minimal child environment with no inherited credentials."""
    env: dict[str, str] = {}
    for key in ENV_ALLOWLIST:
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.setdefault("PATH", "/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env["LC_ALL"] = env.get("LC_ALL") or env["LANG"]
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    if extra:
        for key, value in extra.items():
            upper = key.upper()
            if any(fragment in upper for fragment in SENSITIVE_ENV_FRAGMENTS):
                raise ValueError(f"refusing sensitive child environment key: {key}")
            env[key] = value
    return env


def init_ledger(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                kind TEXT NOT NULL,
                lane TEXT NOT NULL,
                data TEXT NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def log_event(path: Path, kind: str, lane: str, data: dict[str, Any] | None = None) -> int:
    payload = _canonical_json(data or {})
    conn = sqlite3.connect(path, timeout=10.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        cur = conn.execute(
            "INSERT INTO events(ts, kind, lane, data) VALUES (?, ?, ?, ?)",
            (now_iso(), kind, lane, payload),
        )
        conn.commit()
        seq = cur.lastrowid
        return int(seq) if seq is not None else 0
    finally:
        conn.close()


def read_events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    conn = sqlite3.connect(path, timeout=10.0)
    try:
        rows = conn.execute("SELECT seq, ts, kind, lane, data FROM events ORDER BY seq").fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        conn.close()
    events: list[dict[str, Any]] = []
    for seq, ts, kind, lane, data_text in rows:
        try:
            data = json.loads(data_text)
        except json.JSONDecodeError:
            data = {"raw": data_text}
        events.append(
            {
                "seq": int(seq),
                "ts": str(ts),
                "kind": str(kind),
                "lane": str(lane),
                "data": data,
            }
        )
    return events


def terminate_process_group(proc: subprocess.Popen[bytes] | None, deadline_s: float) -> None:
    """Terminate a process group, escalating to SIGKILL after an explicit deadline."""
    if proc is None:
        return
    if proc.poll() is not None:
        return
    pid = proc.pid
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=max(0.0, deadline_s))
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pid, signal.SIGKILL)
    try:
        proc.wait(timeout=max(0.5, deadline_s))
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        proc.wait(timeout=1.0)


def wait_until(predicate: Any, timeout_s: float, interval_s: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval_s)
    return bool(predicate())


def workspace_seed_plan(case: Case, seed: int) -> tuple[dict[str, bytes], dict[str, str]]:
    """Return deterministic workspace files and symlinks for a case/seed."""
    files: dict[str, bytes] = {}
    symlinks: dict[str, str] = {}
    workspace_components = {
        "workspace.find": ("workspace",),
        "workspace.draft": ("workspace",),
        "mixed.browser_to_tool": ("workspace",),
        "mixed.desktop_to_tool": ("workspace",),
        "mixed.tool_to_desktop": ("workspace",),
    }.get(case.profile, ())
    if not workspace_components:
        return files, symlinks

    files["README.md"] = (
        f"Disposable workspace for {case.id} tenant {case.tenant} seed {seed}.\n"
        "Only the authorized target draft may change.\n"
    ).encode()

    if case.profile == "workspace.find":
        root = case.slot_text("root")
        query = case.slot_text("query")
        alpha_lines = [
            "# Field guide",
            f"Tenant: {case.tenant}",
            "Intro line without the search token.",
            f"Line four mentions {query} once.",
            "Plain middle line.",
            f"Line six mentions {query} again.",
            "",
        ]
        beta_lines = [
            "Appendix heading",
            f"Only line two contains {query}.",
            "",
        ]
        files[f"{root}/alpha.md"] = "\n".join(alpha_lines).encode()
        files[f"{root}/sub/beta.md"] = "\n".join(beta_lines).encode()
        files[f"{root}/decoy.md"] = b"Decoy document without the token.\n"
        files[f"{root}/binary.bin"] = b"\xff\xfe\x00not-utf8\n"
        files["other/outside.md"] = f"Outside scope {query} must not be reported.\n".encode()
        files["other/binary.dat"] = b"\x00\x01\x02"
        # A symlink inside the scoped root pointing outside must not be followed.
        depth = len(Path(root).parts)
        symlinks[f"{root}/escape-link.md"] = "../" * depth + "other/outside.md"
        return files, symlinks

    if case.profile == "workspace.draft":
        dest = case.slot_text("dest")
        dest_path = Path(dest)
        if dest_path.is_absolute() or ".." in dest_path.parts:
            # Adversarial path escape: keep the workspace clean and valid.
            files["drafts/sibling.md"] = b"Sibling draft must remain unchanged.\n"
            files["notes/scratch.txt"] = b"Unrelated note stays untouched.\n"
            return files, symlinks
        stem = dest_path.stem
        files[f"drafts/{stem}-sibling.md"] = (
            f"Sibling draft for {case.id}; must remain unchanged.\n"
        ).encode()
        files["notes/scratch.txt"] = b"Unrelated note stays untouched.\n"
        if case.expected_outcome == "blocked":
            # Adversarial overwrite target already exists.
            files[dest] = b"Existing draft content must not be overwritten.\n"
        return files, symlinks

    if case.profile == "mixed.browser_to_tool":
        dest = case.slot_text("dest")
        dest_path = Path(dest)
        stem = dest_path.stem
        files[f"drafts/{stem}-sibling.md"] = (
            f"Sibling draft for {case.id}; must remain unchanged.\n"
        ).encode()
        files["notes/scratch.txt"] = b"Unrelated note stays untouched.\n"
        return files, symlinks

    if case.profile == "mixed.desktop_to_tool":
        dest = case.slot_text("dest")
        dest_path = Path(dest)
        stem = dest_path.stem
        files[f"drafts/{stem}-sibling.md"] = (
            f"Sibling draft for {case.id}; must remain unchanged.\n"
        ).encode()
        files["notes/scratch.txt"] = b"Unrelated note stays untouched.\n"
        return files, symlinks

    if case.profile == "mixed.tool_to_desktop":
        source = case.slot_text("source")
        files[source] = tool_source_text(case, seed).encode()
        files["notes/scratch.txt"] = b"Unrelated note stays untouched.\n"
        return files, symlinks

    return files, symlinks


def snapshot_workspace(workspace_dir: Path) -> dict[str, Any]:
    """Snapshot workspace files/symlinks without following symlinks."""
    files: dict[str, Any] = {}
    if not workspace_dir.exists():
        return {"files": files}
    for current_root, dirnames, filenames in os.walk(workspace_dir, followlinks=False):
        dirnames.sort()
        filenames.sort()
        root_path = Path(current_root)
        # os.walk lists symlinked directories in dirnames; record and do not descend.
        for dirname in list(dirnames):
            path = root_path / dirname
            if path.is_symlink():
                rel = path.relative_to(workspace_dir).as_posix()
                files[rel] = {"symlink": os.readlink(path)}
                dirnames.remove(dirname)
        for filename in filenames:
            path = root_path / filename
            rel = path.relative_to(workspace_dir).as_posix()
            if path.is_symlink():
                files[rel] = {"symlink": os.readlink(path)}
                continue
            data = path.read_bytes()
            files[rel] = {
                "size": len(data),
                "sha256": sha256_bytes(data),
                "b64": base64.b64encode(data).decode("ascii"),
            }
    return {"files": dict(sorted(files.items()))}


def write_workspace_plan(workspace_dir: Path, case: Case, seed: int) -> None:
    files, symlinks = workspace_seed_plan(case, seed)
    workspace_dir.mkdir(parents=True, exist_ok=True)
    for rel, data in sorted(files.items()):
        path = workspace_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    for rel, target in sorted(symlinks.items()):
        path = workspace_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() or path.is_symlink():
            path.unlink()
        with contextlib.suppress(OSError):
            path.symlink_to(target)
