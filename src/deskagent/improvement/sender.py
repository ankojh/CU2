"""Incremental JSONL tailer, sanitizer, durable outbox and batch sender.

Reads only new complete newline-terminated lines from DeskAgent's local run log
directory (default ``~/Library/Application Support/DeskAgent/runs``), persists
file identity, byte offset and pending sanitized batches atomically in a
separate owner-only sender state directory, and uploads batches over either:
- ``ssh``: pinned SSH config alias with no shell, no forwarding and strict host
  key verification, sending batch JSON on stdin to the forced receiver.
- ``file``: fixture/offline mode writing validated batches atomically to an
  inbox directory and verifying durable persistence.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from .receiver import receive_batch_bytes
from .schema import (
    ALLOWED_ORIGINS,
    BATCH_FORMAT_V1,
    INITIAL_BACKFILL_FILES,
    INITIAL_BACKFILL_LINES_PER_FILE,
    MAX_BATCH_BYTES,
    MAX_EVENT_LINE_BYTES,
    MAX_EVENTS_PER_BATCH,
    MAX_OUTBOX_BATCHES,
    MAX_OUTBOX_BYTES,
    SCHEMA_VERSION,
    SchemaValidationError,
    atomic_write_private,
    ensure_private_dir,
    load_or_create_salt,
    parse_strict_json_bytes,
    reject_symlink,
    sanitize_raw_event,
    utc_now_iso,
    validate_host_id,
    validate_source_rev,
    validate_v1_batch,
)

__all__ = [
    "DEFAULT_BACKOFF_BASE_S",
    "DEFAULT_BACKOFF_MAX_S",
    "DEFAULT_RUNS_DIR",
    "INITIAL_BACKFILL_MAX_BYTES",
    "MAX_INCREMENTAL_READ_BYTES",
    "MAX_QUARANTINE_BYTES",
    "MAX_QUARANTINE_FILES",
    "SenderConfig",
    "SenderRunResult",
    "build_ssh_command",
    "main",
    "run_sender_once",
    "sender_status",
]

DEFAULT_RUNS_DIR = Path.home() / "Library" / "Application Support" / "DeskAgent" / "runs"
DEFAULT_BACKOFF_BASE_S = 15.0
DEFAULT_BACKOFF_MAX_S = 900.0
INITIAL_BACKFILL_MAX_BYTES = 256 * 1024
MAX_INCREMENTAL_READ_BYTES = 4 * MAX_BATCH_BYTES
MAX_QUARANTINE_FILES = 16
MAX_QUARANTINE_BYTES = 2 * MAX_BATCH_BYTES
_FILENAME_DAY_RUN_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-([A-Za-z0-9-]+)\.jsonl$")
_SKIPPED_ORIGIN_BUCKETS = ("command", "test", "missing", "invalid", "unreadable")


@dataclass(frozen=True)
class SenderConfig:
    host: str
    runs_dir: Path
    state_dir: Path
    source_rev: str = "unknown"
    mode: str = "file"
    inbox_dir: Path | None = None
    ssh_alias: str | None = None
    ssh_config: Path | None = None
    known_hosts: Path | None = None
    identity_file: Path | None = None
    ssh_bin: str = "ssh"
    ssh_timeout_s: float = 30.0
    max_batch_bytes: int = MAX_BATCH_BYTES
    max_events_per_batch: int = MAX_EVENTS_PER_BATCH
    backfill_files: int = INITIAL_BACKFILL_FILES
    backfill_lines: int = INITIAL_BACKFILL_LINES_PER_FILE
    backfill_max_bytes: int = INITIAL_BACKFILL_MAX_BYTES
    max_outbox_batches: int = MAX_OUTBOX_BATCHES
    max_outbox_bytes: int = MAX_OUTBOX_BYTES
    backoff_base_s: float = DEFAULT_BACKOFF_BASE_S
    backoff_max_s: float = DEFAULT_BACKOFF_MAX_S
    force_retry: bool = False


@dataclass(frozen=True)
class SenderRunResult:
    ok: bool
    scanned_files: int
    new_events: int
    enqueued_batches: int
    sent_batches: int
    duplicate_batches: int
    pending_outbox: int
    dropped_overflow: int
    gaps: int
    malformed: int
    unknown_events: int
    pruned_files: int
    replaced_files: int
    backfill_truncated: int
    deferred_backoff: bool
    last_error: str | None = None
    skipped_by_origin: dict[str, int] = field(default_factory=dict)
    quarantined_batches: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "scanned_files": self.scanned_files,
            "new_events": self.new_events,
            "enqueued_batches": self.enqueued_batches,
            "sent_batches": self.sent_batches,
            "duplicate_batches": self.duplicate_batches,
            "pending_outbox": self.pending_outbox,
            "dropped_overflow": self.dropped_overflow,
            "gaps": self.gaps,
            "malformed": self.malformed,
            "unknown_events": self.unknown_events,
            "pruned_files": self.pruned_files,
            "replaced_files": self.replaced_files,
            "backfill_truncated": self.backfill_truncated,
            "deferred_backoff": self.deferred_backoff,
            "last_error": self.last_error,
            "skipped_by_origin": dict(self.skipped_by_origin),
            "quarantined_batches": self.quarantined_batches,
        }


@dataclass(frozen=True)
class _PendingEvent:
    event: dict[str, Any]
    end_offset: int
    sets_ended: bool = False
    sets_start_sent: bool = False
    run_t0_s: float | None = None
    malformed_delta: int = 0


@dataclass(frozen=True)
class _FileScanResult:
    items: list[_PendingEvent]
    base_offset: int
    end_offset: int
    trailing_malformed: int
    run_hint: str | None
    had_lines: bool


@dataclass(frozen=True)
class _FlushResult:
    ok: bool
    sent: int
    duplicates: int
    deferred: bool
    last_error: str | None


def _default_state() -> dict[str, Any]:
    return {
        "v": 1,
        "backfill_done": False,
        "seq": 0,
        "files": {},
        "health": {
            "gaps": 0,
            "malformed": 0,
            "dropped_overflow": 0,
            "unknown_events": 0,
            "pruned_files": 0,
            "replaced_files": 0,
            "backfill_truncated": 0,
        },
        "skipped_by_origin": {k: 0 for k in _SKIPPED_ORIGIN_BUCKETS},
        "quarantined_batches": 0,
        "retry": {
            "consecutive_failures": 0,
            "next_attempt_at": 0.0,
            "last_error": None,
            "last_sync_at": None,
        },
    }


def _state_path(state_dir: Path) -> Path:
    return state_dir / "tail_state.json"


def _outbox_dir(state_dir: Path) -> Path:
    return state_dir / "outbox"


def _quarantine_dir(state_dir: Path) -> Path:
    return state_dir / "quarantine"


def _load_state(state_dir: Path) -> dict[str, Any]:
    ensure_private_dir(state_dir)
    path = _state_path(state_dir)
    reject_symlink(path)
    if not path.exists():
        return _default_state()
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        state = _default_state()
        state["health"]["gaps"] += 1
        return state
    if not isinstance(parsed, dict) or parsed.get("v") != 1:
        return _default_state()
    base = _default_state()
    base["backfill_done"] = bool(parsed.get("backfill_done", False))
    base["seq"] = int(parsed.get("seq", 0)) if type(parsed.get("seq")) is int else 0
    if isinstance(parsed.get("files"), dict):
        base["files"] = parsed["files"]
    if isinstance(parsed.get("health"), dict):
        for k in base["health"]:
            v = parsed["health"].get(k, 0)
            if type(v) is int and v >= 0:
                base["health"][k] = v
    if isinstance(parsed.get("skipped_by_origin"), dict):
        for k in _SKIPPED_ORIGIN_BUCKETS:
            v = parsed["skipped_by_origin"].get(k, 0)
            if type(v) is int and v >= 0:
                base["skipped_by_origin"][k] = v
    q_count = parsed.get("quarantined_batches", 0)
    if type(q_count) is int and q_count >= 0:
        base["quarantined_batches"] = q_count
    if isinstance(parsed.get("retry"), dict):
        r = parsed["retry"]
        if type(r.get("consecutive_failures")) is int and r["consecutive_failures"] >= 0:
            base["retry"]["consecutive_failures"] = r["consecutive_failures"]
        if type(r.get("next_attempt_at")) in (int, float) and r["next_attempt_at"] >= 0:
            base["retry"]["next_attempt_at"] = float(r["next_attempt_at"])
        if isinstance(r.get("last_error"), str) or r.get("last_error") is None:
            base["retry"]["last_error"] = r.get("last_error")
        if isinstance(r.get("last_sync_at"), str) or r.get("last_sync_at") is None:
            base["retry"]["last_sync_at"] = r.get("last_sync_at")
    return base


def _save_state(state_dir: Path, state: dict[str, Any]) -> None:
    payload = (json.dumps(state, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    atomic_write_private(_state_path(state_dir), payload)


def _file_name_hash(name: str, salt: bytes) -> str:
    return hashlib.sha256(salt + b"\x00file\x00" + name.encode("utf-8", "replace")).hexdigest()[:24]


def _extract_filename_hints(name: str) -> tuple[str | None, str | None]:
    match = _FILENAME_DAY_RUN_RE.match(name)
    if match:
        return match.group(1), match.group(2)
    return None, None


def _is_self_event(raw: dict[str, Any]) -> bool:
    if raw.get("improvement_self") is True:
        return True
    src = raw.get("source")
    return isinstance(src, str) and src.strip().lower() == "improvement_loop"


def _make_batch_id(host: str, seq_start: int, events: list[dict[str, Any]]) -> str:
    material = {
        "host": host,
        "seq_start": seq_start,
        "keys": [str(e.get("event_key", "")) for e in events],
    }
    raw = json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def _file_size_safe(path: Path) -> int:
    try:
        return int(path.lstat().st_size)
    except OSError:
        return 0


def _outbox_files(outbox: Path) -> list[Path]:
    ensure_private_dir(outbox)
    return sorted(
        p for p in outbox.iterdir() if p.name.endswith(".json") and (p.is_symlink() or p.is_file())
    )


def _quarantine_outbox_batch(batch_path: Path, config: SenderConfig, state: dict[str, Any]) -> None:
    """Move an unreadable/invalid outbox file to a private bounded quarantine dir."""
    state["quarantined_batches"] = int(state.get("quarantined_batches", 0)) + 1
    try:
        st = os.lstat(batch_path)
    except OSError:
        return
    if not stat.S_ISREG(st.st_mode) or int(st.st_size) > MAX_QUARANTINE_BYTES:
        with contextlib.suppress(OSError):
            batch_path.unlink(missing_ok=True)
        return
    incoming_size = int(st.st_size)
    try:
        qdir = ensure_private_dir(_quarantine_dir(config.state_dir))
        existing: list[tuple[int, str, Path, int]] = []
        total_bytes = 0
        for entry in qdir.iterdir():
            try:
                est = os.lstat(entry)
            except OSError:
                continue
            if not stat.S_ISREG(est.st_mode):
                with contextlib.suppress(OSError):
                    entry.unlink(missing_ok=True)
                continue
            esize = int(est.st_size)
            existing.append((int(est.st_mtime_ns), entry.name, entry, esize))
            total_bytes += esize
        existing.sort()
        remaining = len(existing)
        for _, _, old_path, old_size in existing:
            if (
                remaining < MAX_QUARANTINE_FILES
                and total_bytes + incoming_size <= MAX_QUARANTINE_BYTES
            ):
                break
            with contextlib.suppress(OSError):
                old_path.unlink(missing_ok=True)
                remaining -= 1
                total_bytes -= old_size
        dest = qdir / batch_path.name
        if dest.exists() or dest.is_symlink():
            dest = qdir / f"{time.time_ns()}-{batch_path.name}"
        os.replace(batch_path, dest)
        with contextlib.suppress(OSError):
            os.chmod(dest, 0o600)
    except OSError:
        with contextlib.suppress(OSError):
            batch_path.unlink(missing_ok=True)


def _enqueue_events(
    events: list[dict[str, Any]],
    *,
    config: SenderConfig,
    state: dict[str, Any],
) -> tuple[int, int, int, bool]:
    """Enqueue events into the durable outbox.

    Returns ``(enqueued_batches, consumed_events, accepted_events, hit_outbox_limit)``.
    When the outbox cannot accept another batch and is already non-empty, stops
    without advancing past or dropping the remaining events.
    """
    if not events:
        return 0, 0, 0, False
    outbox = ensure_private_dir(_outbox_dir(config.state_dir))
    existing = _outbox_files(outbox)
    current_count = len(existing)
    current_bytes = sum(_file_size_safe(p) for p in existing)
    enqueued = 0
    accepted = 0
    hit_limit = False

    if config.max_events_per_batch < 1:
        raise ValueError("max_events_per_batch must be positive")
    idx = 0
    consumed = 0
    while idx < len(events):
        batch_start = idx
        chunk: list[dict[str, Any]] = []
        health_snapshot = dict(state["health"])
        health_snapshot["pending_outbox"] = current_count + enqueued
        rev = events[idx]["source_rev"]
        batch = {
            "v": SCHEMA_VERSION,
            "format": BATCH_FORMAT_V1,
            "batch_id": "0" * 32,
            "host": config.host,
            "source_rev": rev,
            "created_at": utc_now_iso(),
            "events": chunk,
            "health": health_snapshot,
        }
        # A fixed-width ID and empty [] give the exact overhead. Measure each
        # additional item once instead of serializing every prefix of the batch.
        size = len(json.dumps(batch, separators=(",", ":"), allow_nan=False)) + 1
        while idx < len(events) and len(chunk) < config.max_events_per_batch:
            item = events[idx]
            if item["source_rev"] != rev:
                break
            extra = len(json.dumps(item, separators=(",", ":"), allow_nan=False)) + bool(chunk)
            if size + extra > config.max_batch_bytes:
                if not chunk:
                    state["health"]["malformed"] += 1
                    idx += 1
                    consumed = idx
                break
            chunk.append(item)
            size += extra
            idx += 1
        if not chunk:
            continue
        batch_id = _make_batch_id(config.host, int(chunk[0]["seq"]), chunk)
        batch["batch_id"] = batch_id
        validate_v1_batch(batch, expected_host=config.host, max_events=config.max_events_per_batch)
        data = (
            json.dumps(batch, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
        ).encode("utf-8")

        if (
            current_count + enqueued >= config.max_outbox_batches
            or current_bytes + len(data) > config.max_outbox_bytes
        ):
            if current_count + enqueued == 0:
                # Empty outbox still cannot fit this single batch; drop so we don't wedge.
                state["health"]["dropped_overflow"] += len(chunk)
                consumed = idx
                continue
            consumed = batch_start
            hit_limit = True
            break

        seq_tag = int(chunk[0]["seq"])
        target = outbox / f"{seq_tag:012d}-{batch_id}.json"
        atomic_write_private(target, data)
        enqueued += 1
        accepted += len(chunk)
        current_bytes += len(data)
        consumed = idx

    return enqueued, consumed, accepted, hit_limit


def _run_revision(raw: dict[str, Any], config: SenderConfig) -> str:
    revision = validate_source_rev(raw.get("source_rev"))
    return revision if revision != "unknown" else validate_source_rev(config.source_rev)


def _classify_run_origin(raw: Mapping[str, Any]) -> str:
    if "origin" not in raw or raw["origin"] is None:
        return "missing"
    value = raw["origin"]
    if not isinstance(value, str):
        return "invalid"
    normalized = value.strip().lower()
    return normalized if normalized in ALLOWED_ORIGINS else "invalid"


def _record_skipped_origin(meta: dict[str, Any], state: dict[str, Any], bucket: str) -> None:
    if bucket not in _SKIPPED_ORIGIN_BUCKETS:
        bucket = "invalid"
    if meta.get("origin_counted") is not None:
        return
    meta["origin_counted"] = bucket
    counts = state.setdefault("skipped_by_origin", {k: 0 for k in _SKIPPED_ORIGIN_BUCKETS})
    counts[bucket] = int(counts.get(bucket, 0)) + 1


def _open_regular_nofollow(path: Path) -> BinaryIO:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


def _read_header_from_fh(
    fh: BinaryIO,
) -> tuple[str | None, str, str | None, float | None, dict[str, Any] | None]:
    """Read line 1 from an open handle; return (header_hash, origin, rev, t0, parsed)."""
    fh.seek(0)
    head = fh.read(MAX_EVENT_LINE_BYTES + 1)
    nl = head.find(b"\n")
    if nl < 0 or nl > MAX_EVENT_LINE_BYTES:
        return None, "unreadable", None, None, None
    body = head[:nl].rstrip(b"\r")
    header_hash = hashlib.sha256(body).hexdigest()
    if not body:
        return header_hash, "missing", None, None, None
    try:
        parsed = parse_strict_json_bytes(body, max_bytes=MAX_EVENT_LINE_BYTES)
    except (SchemaValidationError, OverflowError, RecursionError, ValueError):
        return header_hash, "unreadable", None, None, None
    if not isinstance(parsed, dict) or parsed.get("event") != "run_start":
        return header_hash, "missing", None, None, None
    origin = _classify_run_origin(parsed)
    rev = validate_source_rev(parsed.get("source_rev"))
    at_val = parsed.get("at")
    t0: float | None = None
    if isinstance(at_val, (int, float)) and not isinstance(at_val, bool) and at_val >= 0:
        with contextlib.suppress(OverflowError):
            t0 = float(at_val)
    return header_hash, origin, rev, t0, parsed


def _apply_header_tuple(
    header_hash: str | None,
    header_origin: str,
    header_rev: str | None,
    header_t0: float | None,
    meta: dict[str, Any],
    config: SenderConfig,
    state: dict[str, Any],
) -> None:
    if header_hash is not None:
        meta["header_hash"] = header_hash
    meta["origin"] = header_origin
    if header_origin == "user":
        meta["source_rev"] = (
            header_rev
            if header_rev and header_rev != "unknown"
            else validate_source_rev(config.source_rev)
        )
        if header_t0 is not None:
            meta["run_t0_s"] = header_t0
    else:
        _record_skipped_origin(meta, state, header_origin)


def _reset_file_meta(meta: dict[str, Any]) -> None:
    meta["run_t0_s"] = None
    meta["ended"] = False
    meta.pop("unread_tail", None)
    meta.pop("source_rev", None)
    meta.pop("origin", None)
    meta.pop("origin_counted", None)
    meta.pop("skip_partial", None)
    meta.pop("header_hash", None)
    meta.pop("start_sent", None)
    meta.pop("run_hint", None)


def _scan_single_file(
    path: Path,
    *,
    meta: dict[str, Any],
    salt: bytes,
    config: SenderConfig,
    state: dict[str, Any],
    is_initial_backfill: bool,
) -> _FileScanResult:
    with _open_regular_nofollow(path) as fh:
        st = os.fstat(fh.fileno())
        dev = int(st.st_dev)
        ino = int(st.st_ino)
        size = int(st.st_size)

        prev_dev = meta.get("dev")
        prev_ino = meta.get("ino")
        prev_offset = int(meta.get("offset", 0))
        if prev_dev is not None and prev_ino is not None and (prev_dev != dev or prev_ino != ino):
            state["health"]["replaced_files"] += 1
            prev_offset = 0
            _reset_file_meta(meta)
        elif size < prev_offset:
            state["health"]["gaps"] += 1
            prev_offset = 0
            _reset_file_meta(meta)

        header_info: tuple[str | None, str, str | None, float | None, dict[str, Any] | None] | None
        header_info = None
        if prev_offset > 0:
            header_info = _read_header_from_fh(fh)
            h_hash, h_origin, h_rev, h_t0, _ = header_info
            prev_header_hash = meta.get("header_hash")
            rewritten = False
            if prev_header_hash is not None:
                rewritten = h_hash != prev_header_hash
            elif meta.get("origin") is not None:
                rewritten = (meta.get("origin") == "user") != (h_origin == "user")
            if rewritten:
                state["health"]["gaps"] += 1
                prev_offset = 0
                _reset_file_meta(meta)
            else:
                if "header_hash" not in meta and "start_sent" not in meta:
                    # Legacy state saved before header hashing: don't replay run_start
                    # for already-active user runs, but keep False for skipped files.
                    meta["start_sent"] = meta.get("origin") == "user"
                if h_hash is not None:
                    meta["header_hash"] = h_hash
                if "origin" not in meta:
                    _apply_header_tuple(h_hash, h_origin, h_rev, h_t0, meta, config, state)

        if prev_offset == 0:
            _reset_file_meta(meta)
        meta["dev"] = dev
        meta["ino"] = ino

        start_offset = prev_offset
        synthetic_start_raw: dict[str, Any] | None = None
        synthetic_start_offset = 0
        backfill_skipped_start = False

        if is_initial_backfill and prev_offset == 0 and size > 0:
            max_bytes = max(1, int(config.backfill_max_bytes))
            tail_start = max(0, size - max_bytes)
            fh.seek(tail_start)
            raw_tail = fh.read(max_bytes)
            base_offset = tail_start
            if tail_start > 0:
                header_info = _read_header_from_fh(fh)
                h_hash, h_origin, h_rev, h_t0, h_raw = header_info
                _apply_header_tuple(h_hash, h_origin, h_rev, h_t0, meta, config, state)
                meta["start_sent"] = False
                synthetic_start_raw = h_raw if h_origin == "user" else None
                synthetic_start_offset = 0
                backfill_skipped_start = True
                first_nl = raw_tail.find(b"\n")
                if first_nl < 0:
                    meta["offset"] = size
                    meta["skip_partial"] = True
                    state["health"]["backfill_truncated"] += 1
                    return _FileScanResult([], size, size, 0, meta.get("run_hint"), False)
                raw_tail = raw_tail[first_nl + 1 :]
                base_offset = tail_start + first_nl + 1
                state["health"]["backfill_truncated"] += 1
            last_nl = raw_tail.rfind(b"\n")
            if last_nl < 0:
                meta["offset"] = base_offset
                return _FileScanResult([], base_offset, base_offset, 0, meta.get("run_hint"), False)
            complete_region = raw_tail[: last_nl + 1]
            lines_with_offsets: list[tuple[int, bytes]] = []
            pos = base_offset
            for line in complete_region.splitlines(keepends=True):
                lines_with_offsets.append((pos, line))
                pos += len(line)
            if tail_start == 0 and lines_with_offsets:
                header_info = _read_header_from_fh(fh)
                if header_info[0] is not None:
                    meta["header_hash"] = header_info[0]
            if len(lines_with_offsets) > config.backfill_lines:
                cutoff = len(lines_with_offsets) - config.backfill_lines
                state["health"]["backfill_truncated"] += cutoff
                early_unreadable = False
                for early_offset, early_line in lines_with_offsets[:cutoff]:
                    try:
                        parsed = parse_strict_json_bytes(
                            early_line.rstrip(b"\r\n"), max_bytes=MAX_EVENT_LINE_BYTES
                        )
                    except Exception:
                        early_unreadable = True
                        continue
                    if isinstance(parsed, dict) and parsed.get("event") == "run_start":
                        if "origin" not in meta:
                            meta["origin"] = _classify_run_origin(parsed)
                        meta["source_rev"] = _run_revision(parsed, config)
                        at_val = parsed.get("at")
                        if (
                            isinstance(at_val, (int, float))
                            and not isinstance(at_val, bool)
                            and at_val >= 0
                        ):
                            with contextlib.suppress(OverflowError):
                                meta["run_t0_s"] = float(at_val)
                        if meta.get("origin") == "user" and synthetic_start_raw is None:
                            synthetic_start_raw = parsed
                            synthetic_start_offset = early_offset
                if "origin" not in meta and early_unreadable:
                    meta["origin"] = "unreadable"
                meta["start_sent"] = False
                backfill_skipped_start = True
                lines_with_offsets = lines_with_offsets[-config.backfill_lines :]
            new_offset = base_offset + last_nl + 1
            cursor_base = lines_with_offsets[0][0] if lines_with_offsets else new_offset
        else:
            if size == start_offset:
                return _FileScanResult(
                    [], start_offset, start_offset, 0, meta.get("run_hint"), False
                )
            fh.seek(start_offset)
            chunk = fh.read(MAX_INCREMENTAL_READ_BYTES)
            if meta.get("skip_partial"):
                first_nl = chunk.find(b"\n")
                if first_nl < 0:
                    if len(chunk) == MAX_INCREMENTAL_READ_BYTES:
                        meta["offset"] = start_offset + len(chunk)
                    return _FileScanResult(
                        [],
                        int(meta.get("offset", start_offset)),
                        int(meta.get("offset", start_offset)),
                        0,
                        meta.get("run_hint"),
                        False,
                    )
                start_offset += first_nl + 1
                chunk = chunk[first_nl + 1 :]
                meta["skip_partial"] = False
                meta["offset"] = start_offset
            last_nl = chunk.rfind(b"\n")
            if last_nl < 0:
                if len(chunk) >= MAX_INCREMENTAL_READ_BYTES:
                    # Single line exceeds read window; discard until next newline to avoid stalling.
                    state["health"]["malformed"] += 1
                    meta["offset"] = start_offset + len(chunk)
                    meta["skip_partial"] = True
                    return _FileScanResult(
                        [], int(meta["offset"]), int(meta["offset"]), 0, meta.get("run_hint"), False
                    )
                # Only a partial line written so far; wait for trailing newline.
                return _FileScanResult(
                    [], start_offset, start_offset, 0, meta.get("run_hint"), False
                )
            complete_region = chunk[: last_nl + 1]
            lines_with_offsets = []
            pos = start_offset
            for line in complete_region.splitlines(keepends=True):
                lines_with_offsets.append((pos, line))
                pos += len(line)
            new_offset = start_offset + last_nl + 1
            cursor_base = start_offset
            if prev_offset == 0 and lines_with_offsets:
                header_info = _read_header_from_fh(fh)
                if header_info[0] is not None:
                    meta["header_hash"] = header_info[0]
            if prev_offset > 0 and meta.get("start_sent") is False and header_info is not None:
                _, h_origin, _, _, h_raw = header_info
                if h_origin == "user" and h_raw is not None:
                    synthetic_start_raw = h_raw
                    synthetic_start_offset = 0
                    backfill_skipped_start = True

    day_hint, run_hint = _extract_filename_hints(path.name)
    file_hash = _file_name_hash(path.name, salt)
    run_t0_s: float | None = (
        float(meta["run_t0_s"]) if type(meta.get("run_t0_s")) in (int, float) else None
    )
    pending: list[_PendingEvent] = []
    pending_malformed = 0
    need_synthetic_start = (
        backfill_skipped_start
        and not meta.get("start_sent")
        and synthetic_start_raw is not None
        and meta.get("origin") == "user"
    )
    seq = int(state["seq"])

    for line_offset, raw_line in lines_with_offsets:
        body = raw_line.rstrip(b"\r\n")
        if not body:
            continue
        if len(body) > MAX_EVENT_LINE_BYTES:
            pending_malformed += 1
            continue
        try:
            parsed = parse_strict_json_bytes(body, max_bytes=MAX_EVENT_LINE_BYTES)
        except (SchemaValidationError, OverflowError, RecursionError, ValueError):
            pending_malformed += 1
            continue
        if not isinstance(parsed, dict):
            pending_malformed += 1
            continue
        if _is_self_event(parsed):
            continue
        is_run_start = parsed.get("event") == "run_start"
        if is_run_start:
            if "origin" not in meta:
                meta["origin"] = _classify_run_origin(parsed)
            meta["source_rev"] = _run_revision(parsed, config)
            at_val = parsed.get("at")
            if isinstance(at_val, (int, float)) and not isinstance(at_val, bool) and at_val >= 0:
                try:
                    run_t0_s = float(at_val)
                    meta["run_t0_s"] = run_t0_s
                except OverflowError:
                    pending_malformed += 1
                    continue
        is_result = parsed.get("event") == "result"

        run_origin = meta.get("origin")
        if run_origin != "user":
            _record_skipped_origin(meta, state, str(run_origin) if run_origin else "missing")
            continue

        if need_synthetic_start and not is_run_start and synthetic_start_raw is not None:
            need_synthetic_start = False
            next_seq = seq + 1
            try:
                start_event = sanitize_raw_event(
                    synthetic_start_raw,
                    host_id=config.host,
                    id_salt=salt,
                    source_rev=meta.get("source_rev", config.source_rev),
                    origin="user",
                    seq=next_seq,
                    file_hash=file_hash,
                    line_offset=synthetic_start_offset,
                    run_hint=meta.get("run_hint") or run_hint,
                    run_t0_s=run_t0_s,
                    default_day=day_hint,
                )
            except (SchemaValidationError, OverflowError, RecursionError, ValueError):
                start_event = None
            if start_event is not None:
                seq = next_seq
                pending.append(
                    _PendingEvent(
                        event=start_event,
                        end_offset=line_offset,
                        sets_start_sent=True,
                        run_t0_s=run_t0_s,
                        malformed_delta=pending_malformed,
                    )
                )
                pending_malformed = 0

        next_seq = seq + 1
        try:
            event = sanitize_raw_event(
                parsed,
                host_id=config.host,
                id_salt=salt,
                source_rev=meta.get("source_rev", config.source_rev),
                origin="user",
                seq=next_seq,
                file_hash=file_hash,
                line_offset=line_offset,
                run_hint=meta.get("run_hint") or run_hint,
                run_t0_s=run_t0_s,
                default_day=day_hint,
            )
        except (SchemaValidationError, OverflowError, RecursionError, ValueError):
            pending_malformed += 1
            continue
        seq = next_seq
        if is_run_start:
            need_synthetic_start = False
        pending.append(
            _PendingEvent(
                event=event,
                end_offset=line_offset + len(raw_line),
                sets_ended=is_result,
                sets_start_sent=is_run_start,
                run_t0_s=run_t0_s,
                malformed_delta=pending_malformed,
            )
        )
        pending_malformed = 0

    return _FileScanResult(
        items=pending,
        base_offset=cursor_base,
        end_offset=new_offset,
        trailing_malformed=pending_malformed,
        run_hint=meta.get("run_hint") or run_hint,
        had_lines=True,
    )


def _apply_scan_commit(
    scan: _FileScanResult,
    consumed: int,
    *,
    meta: dict[str, Any],
    state: dict[str, Any],
) -> None:
    if not scan.had_lines:
        return
    if not scan.items:
        meta["offset"] = scan.end_offset
        meta.pop("unread_tail", None)
        state["health"]["malformed"] += scan.trailing_malformed
        meta["run_hint"] = scan.run_hint
        meta["last_seen_at"] = utc_now_iso()
        return
    if consumed == 0:
        meta["offset"] = scan.base_offset
        meta["unread_tail"] = True
        meta["run_hint"] = scan.run_hint
        return
    accepted = scan.items[:consumed]
    for item in accepted:
        state["health"]["malformed"] += item.malformed_delta
        if item.event.get("event_bucket") == "unknown":
            state["health"]["unknown_events"] += 1
        if item.sets_ended:
            meta["ended"] = True
        if item.sets_start_sent:
            meta["start_sent"] = True
        if item.run_t0_s is not None:
            meta["run_t0_s"] = item.run_t0_s
    if consumed >= len(scan.items):
        meta["offset"] = scan.end_offset
        meta.pop("unread_tail", None)
        state["health"]["malformed"] += scan.trailing_malformed
    else:
        meta["offset"] = accepted[-1].end_offset
        meta["unread_tail"] = True
    meta["run_hint"] = scan.run_hint
    meta["last_seen_at"] = utc_now_iso()


def build_ssh_command(config: SenderConfig) -> list[str]:
    """Build a hardened SSH invocation with pinned host key and no shell/forwarding."""
    if not config.ssh_alias:
        raise ValueError("ssh_alias is required in ssh mode")
    if config.ssh_alias.startswith("-") or "\x00" in config.ssh_alias:
        raise ValueError("invalid ssh_alias")
    cmd = [config.ssh_bin]
    if config.ssh_config is not None:
        cmd.extend(["-F", str(config.ssh_config)])
    if config.known_hosts is not None:
        cmd.extend(["-o", f"UserKnownHostsFile={config.known_hosts}"])
    if config.identity_file is not None:
        cmd.extend(["-i", str(config.identity_file), "-o", "IdentitiesOnly=yes"])
    cmd.extend(
        [
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            "ForwardAgent=no",
            "-o",
            "ForwardX11=no",
            "-o",
            "RequestTTY=no",
            "-o",
            "ConnectTimeout=15",
            "--",
            config.ssh_alias,
        ]
    )
    return cmd


def _send_batch_ssh(data: bytes, config: SenderConfig) -> dict[str, Any]:
    cmd = build_ssh_command(config)
    proc = subprocess.run(
        cmd,
        input=data,
        capture_output=True,
        timeout=config.ssh_timeout_s,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ssh_exit_{proc.returncode}")
    try:
        ack = parse_strict_json_bytes(proc.stdout.strip(), max_bytes=16_384)
    except SchemaValidationError as exc:
        raise RuntimeError("invalid_receiver_ack") from exc
    if not isinstance(ack, dict):
        raise RuntimeError("invalid_receiver_ack")
    return ack


def _send_batch_file(data: bytes, config: SenderConfig) -> dict[str, Any]:
    if config.inbox_dir is None:
        raise ValueError("inbox_dir is required in file mode")
    return receive_batch_bytes(
        data,
        host=config.host,
        inbox_dir=config.inbox_dir,
        max_bytes=config.max_batch_bytes,
        max_events=config.max_events_per_batch,
        check_ssh_original_command=False,
    )


def _verify_ack(ack: dict[str, Any], *, expected_host: str, expected_batch_id: str) -> bool:
    return (
        ack.get("ok") is True
        and ack.get("persisted") is True
        and ack.get("host") == expected_host
        and ack.get("batch_id") == expected_batch_id
    )


def _drop_non_user_batch(
    path: Path, raw: bytes, config: SenderConfig, state: dict[str, Any]
) -> bool:
    """Drop a queued batch the receiver would refuse for its origin.

    Batches queued before runs carried an origin can never be accepted, and one
    refused batch at the head would block every later one.
    """
    try:
        batch = validate_v1_batch(
            parse_strict_json_bytes(raw, max_bytes=config.max_batch_bytes),
            expected_host=config.host,
            max_events=config.max_events_per_batch,
        )
    except SchemaValidationError:
        return False
    runs: dict[str, str] = {}
    for event in batch["events"]:
        origin = _classify_run_origin(event)
        if origin != "user":
            runs[str(event["run"])] = origin
    if not runs:
        return False
    counts = state["skipped_by_origin"]
    for bucket in runs.values():
        counts[bucket] = int(counts.get(bucket, 0)) + 1
    path.unlink()
    return True


def _flush_outbox(
    config: SenderConfig,
    state: dict[str, Any],
    *,
    now: float,
    ssh_transport: Callable[[bytes, SenderConfig], dict[str, Any]] | None,
) -> _FlushResult:
    outbox = ensure_private_dir(_outbox_dir(config.state_dir))
    queued = _outbox_files(outbox)
    next_attempt = float(state["retry"]["next_attempt_at"])
    sent = 0
    duplicates = 0
    deferred = False
    last_error: str | None = state["retry"]["last_error"]
    ok = True

    if queued and not config.force_retry and now < next_attempt:
        return _FlushResult(ok=True, sent=0, duplicates=0, deferred=True, last_error=last_error)

    for batch_path in queued:
        try:
            reject_symlink(batch_path)
            raw = batch_path.read_bytes()
        except (OSError, SchemaValidationError):
            _quarantine_outbox_batch(batch_path, config, state)
            continue
        if _drop_non_user_batch(batch_path, raw, config, state):
            continue
        try:
            parsed = parse_strict_json_bytes(raw, max_bytes=config.max_batch_bytes)
            validated = validate_v1_batch(
                parsed,
                expected_host=config.host,
                max_events=config.max_events_per_batch,
            )
        except (SchemaValidationError, OverflowError, RecursionError, ValueError):
            _quarantine_outbox_batch(batch_path, config, state)
            continue

        try:
            batch_id = str(validated["batch_id"])
            if config.mode == "file":
                ack = _send_batch_file(raw, config)
            else:
                transport = ssh_transport or _send_batch_ssh
                ack = transport(raw, config)
            if not _verify_ack(ack, expected_host=config.host, expected_batch_id=batch_id):
                raise RuntimeError("receiver_ack_mismatch")
            if ack.get("duplicate") is True:
                duplicates += 1
            batch_path.unlink()
            sent += 1
            state["retry"]["consecutive_failures"] = 0
            state["retry"]["next_attempt_at"] = 0.0
            state["retry"]["last_error"] = None
            state["retry"]["last_sync_at"] = utc_now_iso()
            last_error = None
        except Exception as exc:
            ok = False
            failures = int(state["retry"]["consecutive_failures"]) + 1
            delay = min(config.backoff_max_s, config.backoff_base_s * (2 ** (failures - 1)))
            state["retry"]["consecutive_failures"] = failures
            state["retry"]["next_attempt_at"] = now + delay
            error_code = "send_failed"
            if isinstance(exc, subprocess.TimeoutExpired):
                error_code = "send_timeout"
            elif re.fullmatch(
                r"ssh_exit_-?[0-9]{1,3}|invalid_receiver_ack|receiver_ack_mismatch|offline",
                str(exc),
            ):
                error_code = str(exc)
            state["retry"]["last_error"] = error_code
            last_error = error_code
            break

    return _FlushResult(
        ok=ok, sent=sent, duplicates=duplicates, deferred=deferred, last_error=last_error
    )


def _outbox_has_items_and_is_full(config: SenderConfig) -> bool:
    outbox = ensure_private_dir(_outbox_dir(config.state_dir))
    existing = _outbox_files(outbox)
    if not existing:
        return False
    if len(existing) >= config.max_outbox_batches:
        return True
    return sum(_file_size_safe(p) for p in existing) >= config.max_outbox_bytes


def _list_run_candidates(runs_dir: Path) -> list[Path]:
    entries: list[tuple[float, str, Path]] = []
    for p in runs_dir.iterdir():
        if not p.name.endswith(".jsonl"):
            continue
        try:
            st = p.lstat()
        except OSError:
            continue
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            continue
        entries.append((st.st_mtime, p.name, p))
    entries.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in entries]


def run_sender_once(
    config: SenderConfig,
    *,
    now_s: Callable[[], float] = time.time,
    ssh_transport: Callable[[bytes, SenderConfig], dict[str, Any]] | None = None,
) -> SenderRunResult:
    """Scan into the outbox first while there is room, then send in turns until done."""
    validate_host_id(config.host)
    if config.mode not in ("ssh", "file"):
        raise ValueError("mode must be 'ssh' or 'file'")
    ensure_private_dir(config.state_dir)
    salt = load_or_create_salt(config.state_dir)
    state = _load_state(config.state_dir)
    now = now_s()

    new_events = 0
    enqueued_total = 0
    sent = 0
    duplicates = 0
    deferred = False
    last_error: str | None = state["retry"]["last_error"]
    ok = True
    scanned_files_seen: set[str] = set()
    seen_before_flush: set[str] = set()
    is_initial = not bool(state.get("backfill_done", False))
    initial_cutoff_done = False
    files_state: dict[str, dict[str, Any]] = state["files"]
    outbox = ensure_private_dir(_outbox_dir(config.state_dir))

    def _reconcile_disappeared(present_hashes: set[str]) -> None:
        disappeared = [h for h in list(files_state.keys()) if h not in present_hashes]
        for h in disappeared:
            old_meta = files_state.pop(h)
            seen_before_flush.discard(h)
            state["health"]["pruned_files"] += 1
            if not old_meta.get("ended") or old_meta.get("unread_tail"):
                state["health"]["gaps"] += 1
        untracked_gone = [h for h in list(seen_before_flush) if h not in present_hashes]
        for h in untracked_gone:
            seen_before_flush.discard(h)
            state["health"]["pruned_files"] += 1
            state["health"]["gaps"] += 1

    while True:
        hit_limit = False
        consumed_this_turn = 0
        if config.runs_dir.exists() and config.runs_dir.is_dir():
            candidates = _list_run_candidates(config.runs_dir)
            present_hashes: set[str] = set()
            if is_initial and not initial_cutoff_done and len(candidates) > config.backfill_files:
                cutoff = len(candidates) - config.backfill_files
                skipped = candidates[:cutoff]
                candidates = candidates[cutoff:]
                for s_path in skipped:
                    try:
                        with _open_regular_nofollow(s_path) as s_fh:
                            st_skip = os.fstat(s_fh.fileno())
                            s_hash_header, _, _, _, _ = _read_header_from_fh(s_fh)
                            skip_partial = False
                            if int(st_skip.st_size) > 0:
                                s_fh.seek(int(st_skip.st_size) - 1)
                                skip_partial = s_fh.read(1) != b"\n"
                    except (OSError, SchemaValidationError):
                        state["health"]["gaps"] += 1
                        continue
                    s_hash = _file_name_hash(s_path.name, salt)
                    present_hashes.add(s_hash)
                    meta_skip: dict[str, Any] = {
                        "dev": int(st_skip.st_dev),
                        "ino": int(st_skip.st_ino),
                        "offset": int(st_skip.st_size),
                        "ended": True,
                        "skip_partial": skip_partial,
                        "run_t0_s": None,
                        "start_sent": False,
                    }
                    if s_hash_header is not None:
                        meta_skip["header_hash"] = s_hash_header
                    files_state[s_hash] = meta_skip
                state["health"]["backfill_truncated"] += len(skipped)
            initial_cutoff_done = True

            # Record all present files before scanning so stopping early on a full
            # outbox never miscounts untouched files as pruned, and any file that
            # disappears during the upload is counted as a gap.
            for path in candidates:
                h = _file_name_hash(path.name, salt)
                present_hashes.add(h)
                seen_before_flush.add(h)

            if _outbox_has_items_and_is_full(config):
                hit_limit = True
            else:
                initial_seq = int(state["seq"])
                all_events: list[dict[str, Any]] = []
                file_entries: list[tuple[dict[str, Any], _FileScanResult, int, int]] = []
                for path in candidates:
                    try:
                        reject_symlink(path)
                    except (OSError, SchemaValidationError):
                        state["health"]["gaps"] += 1
                        continue
                    f_hash = _file_name_hash(path.name, salt)
                    meta = files_state.setdefault(f_hash, {"offset": 0, "ended": False})
                    scanned_files_seen.add(f_hash)
                    try:
                        scan = _scan_single_file(
                            path,
                            meta=meta,
                            salt=salt,
                            config=config,
                            state=state,
                            is_initial_backfill=is_initial,
                        )
                    except OSError:
                        state["health"]["gaps"] += 1
                        continue
                    start_idx = len(all_events)
                    if scan.items:
                        state["seq"] = int(scan.items[-1].event["seq"])
                    all_events.extend(item.event for item in scan.items)
                    end_idx = len(all_events)
                    file_entries.append((meta, scan, start_idx, end_idx))

                enqueued, consumed, accepted, hit_limit = _enqueue_events(
                    all_events, config=config, state=state
                )
                enqueued_total += enqueued
                consumed_this_turn = consumed
                new_events += accepted
                for meta, scan, start_idx, end_idx in file_entries:
                    file_consumed = max(0, min(consumed, end_idx) - start_idx)
                    _apply_scan_commit(scan, file_consumed, meta=meta, state=state)
                state["seq"] = int(all_events[consumed - 1]["seq"]) if consumed > 0 else initial_seq
                state["backfill_done"] = True

            # Track pruned files (DeskAgent prunes at 50 files).
            _reconcile_disappeared(present_hashes)
        else:
            state["health"]["gaps"] += 1
        _save_state(config.state_dir, state)

        outbox_before = len(_outbox_files(outbox))
        flush = _flush_outbox(config, state, now=now, ssh_transport=ssh_transport)
        sent += flush.sent
        duplicates += flush.duplicates
        deferred = flush.deferred
        last_error = flush.last_error
        ok = flush.ok
        _save_state(config.state_dir, state)

        if not hit_limit or not flush.ok or flush.deferred:
            break
        outbox_after = len(_outbox_files(outbox))
        if outbox_after >= outbox_before and consumed_this_turn == 0:
            break

    pending_after = len(_outbox_files(outbox))
    health = state["health"]
    return SenderRunResult(
        ok=ok,
        scanned_files=len(scanned_files_seen),
        new_events=new_events,
        enqueued_batches=enqueued_total,
        sent_batches=sent,
        duplicate_batches=duplicates,
        pending_outbox=pending_after,
        dropped_overflow=int(health["dropped_overflow"]),
        gaps=int(health["gaps"]),
        malformed=int(health["malformed"]),
        unknown_events=int(health["unknown_events"]),
        pruned_files=int(health["pruned_files"]),
        replaced_files=int(health["replaced_files"]),
        backfill_truncated=int(health["backfill_truncated"]),
        deferred_backoff=deferred,
        last_error=last_error,
        skipped_by_origin=dict(state["skipped_by_origin"]),
        quarantined_batches=int(state["quarantined_batches"]),
    )


def sender_status(state_dir: Path) -> dict[str, Any]:
    """Return sanitized sender status without leaking filenames or content."""
    state = _load_state(state_dir)
    outbox = _outbox_dir(state_dir)
    queued = _outbox_files(outbox) if outbox.exists() else []
    total_bytes = sum(_file_size_safe(p) for p in queued)
    return {
        "ok": True,
        "backfill_done": bool(state["backfill_done"]),
        "tracked_files": len(state["files"]),
        "seq": int(state["seq"]),
        "pending_outbox_batches": len(queued),
        "pending_outbox_bytes": total_bytes,
        "health": dict(state["health"]),
        "skipped_by_origin": dict(state["skipped_by_origin"]),
        "quarantined_batches": int(state["quarantined_batches"]),
        "retry": dict(state["retry"]),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="improvement-sender",
        description="Incremental content-free CU2 RunLog tailer and batch sender.",
    )
    parser.add_argument("action", nargs="?", choices=("once", "status"), default="once")
    parser.add_argument("--host", required=True, help="Pseudonymous host alias (e.g. bmbp).")
    parser.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    parser.add_argument(
        "--state-dir", type=Path, required=True, help="Separate owner-only sender state directory."
    )
    parser.add_argument("--source-rev", default="unknown")
    parser.add_argument("--mode", choices=("ssh", "file"), default="ssh")
    parser.add_argument(
        "--inbox-dir", type=Path, default=None, help="Target inbox dir for file mode."
    )
    parser.add_argument("--ssh-alias", default=None, help="Pinned SSH config host alias.")
    parser.add_argument(
        "--ssh-config", type=Path, default=None, help="Optional pinned SSH config file."
    )
    parser.add_argument(
        "--known-hosts", type=Path, default=None, help="Optional pinned known_hosts file."
    )
    parser.add_argument(
        "--identity-file", type=Path, default=None, help="Dedicated per-host SSH key."
    )
    parser.add_argument("--ssh-bin", default="ssh")
    parser.add_argument("--max-batch-bytes", type=int, default=MAX_BATCH_BYTES)
    parser.add_argument("--max-events", type=int, default=MAX_EVENTS_PER_BATCH)
    parser.add_argument("--backfill-files", type=int, default=INITIAL_BACKFILL_FILES)
    parser.add_argument("--backfill-lines", type=int, default=INITIAL_BACKFILL_LINES_PER_FILE)
    parser.add_argument("--backfill-max-bytes", type=int, default=INITIAL_BACKFILL_MAX_BYTES)
    parser.add_argument("--max-outbox-batches", type=int, default=MAX_OUTBOX_BATCHES)
    parser.add_argument("--max-outbox-bytes", type=int, default=MAX_OUTBOX_BYTES)
    parser.add_argument("--force-retry", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.action == "status":
        payload = sender_status(args.state_dir)
        print(json.dumps(payload, indent=2 if not args.json else None, sort_keys=True))
        return 0
    config = SenderConfig(
        host=args.host,
        runs_dir=args.runs_dir,
        state_dir=args.state_dir,
        source_rev=args.source_rev,
        mode=args.mode,
        inbox_dir=args.inbox_dir,
        ssh_alias=args.ssh_alias,
        ssh_config=args.ssh_config,
        known_hosts=args.known_hosts,
        identity_file=args.identity_file,
        ssh_bin=args.ssh_bin,
        max_batch_bytes=args.max_batch_bytes,
        max_events_per_batch=args.max_events,
        backfill_files=args.backfill_files,
        backfill_lines=args.backfill_lines,
        backfill_max_bytes=args.backfill_max_bytes,
        max_outbox_batches=args.max_outbox_batches,
        max_outbox_bytes=args.max_outbox_bytes,
        force_retry=args.force_retry,
    )
    result = run_sender_once(config)
    print(json.dumps(result.to_dict(), indent=2 if not args.json else None, sort_keys=True))
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
