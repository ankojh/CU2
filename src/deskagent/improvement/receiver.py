"""Forced-command stdin receiver for content-free DeskAgent telemetry batches.

Intended to be pinned in ``authorized_keys`` with::

    command="/path/to/python3.12 /path/to/scripts/improvement_receiver.py --host bmbp --inbox-dir /path/to/inbox",no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc ssh-ed25519 ...

Guarantees:
- Host identity is fixed by CLI argument (``--host``); stdin never overrides it.
- Refuses any non-empty ``SSH_ORIGINAL_COMMAND`` (no shell/command/path execution).
- Caps stdin size before parsing; rejects duplicate JSON keys, NUL bytes and NaN/Inf.
- Validates the batch envelope and every enclosed event against schema v1.
- Persists durably (0700/0600, fsync file and directory) before emitting ACK.
- Idempotent on replay: identical batch_id + bytes returns ``duplicate: true``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from .schema import (
    MAX_BATCH_BYTES,
    MAX_EVENTS_PER_BATCH,
    SchemaValidationError,
    atomic_write_private,
    ensure_private_dir,
    parse_strict_json_bytes,
    reject_symlink,
    utc_now_iso,
    validate_host_id,
    validate_v1_batch,
)

__all__ = [
    "EXIT_BAD_REQUEST",
    "EXIT_OK",
    "EXIT_STORAGE_ERROR",
    "ReceiverError",
    "main",
    "receive_batch_bytes",
]

EXIT_OK = 0
EXIT_BAD_REQUEST = 2
EXIT_STORAGE_ERROR = 5

DEFAULT_INBOX_DIR = Path.home() / ".local" / "state" / "deskagent-improvement" / "inbox"


class ReceiverError(RuntimeError):
    """Typed rejection raised when an incoming telemetry batch is refused."""

    def __init__(self, code: str, message: str, *, exit_code: int = EXIT_BAD_REQUEST) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode("utf-8")


def receive_batch_bytes(
    raw: bytes,
    *,
    host: str,
    inbox_dir: Path,
    max_bytes: int = MAX_BATCH_BYTES,
    max_events: int = MAX_EVENTS_PER_BATCH,
    check_ssh_original_command: bool = True,
) -> dict[str, Any]:
    """Validate and durably persist one v1 telemetry batch, returning the ACK dict."""
    if check_ssh_original_command and os.environ.get("SSH_ORIGINAL_COMMAND", "").strip():
        raise ReceiverError(
            "command_rejected",
            "receiver does not accept remote shell commands or arguments",
        )
    try:
        safe_host = validate_host_id(host)
    except SchemaValidationError as exc:
        raise ReceiverError("invalid_host", str(exc)) from exc

    if len(raw) > max_bytes:
        raise ReceiverError("payload_too_large", f"batch exceeds {max_bytes} byte limit")
    if not raw.strip():
        raise ReceiverError("empty_payload", "batch payload is empty")

    try:
        parsed = parse_strict_json_bytes(raw, max_bytes=max_bytes)
        validated = validate_v1_batch(parsed, expected_host=safe_host, max_events=max_events)
    except SchemaValidationError as exc:
        raise ReceiverError("validation_failed", str(exc)) from exc

    non_user_count = sum(1 for item in validated["events"] if item.get("origin") != "user")
    if non_user_count:
        raise ReceiverError(
            "non_user_origin",
            f"batch contains {non_user_count} event(s) without origin=user",
        )

    batch_id = str(validated["batch_id"])
    canonical = _canonical_json_bytes(validated)
    digest = hashlib.sha256(canonical).hexdigest()

    try:
        host_dir = ensure_private_dir(inbox_dir / safe_host)
        target = host_dir / f"{batch_id}.json"
        reject_symlink(target)
        if target.exists():
            existing = target.read_bytes()
            existing_digest = hashlib.sha256(existing).hexdigest()
            if existing_digest != digest:
                raise ReceiverError(
                    "batch_id_conflict", "batch_id already stored with different bytes"
                )
            return {
                "ok": True,
                "persisted": True,
                "duplicate": True,
                "host": safe_host,
                "batch_id": batch_id,
                "event_count": len(validated["events"]),
                "sha256": digest,
                "received_at": utc_now_iso(),
            }
        atomic_write_private(target, canonical)
    except ReceiverError:
        raise
    except (OSError, SchemaValidationError) as exc:
        raise ReceiverError(
            "storage_error", f"failed to persist batch: {exc}", exit_code=EXIT_STORAGE_ERROR
        ) from exc

    return {
        "ok": True,
        "persisted": True,
        "duplicate": False,
        "host": safe_host,
        "batch_id": batch_id,
        "event_count": len(validated["events"]),
        "sha256": digest,
        "received_at": utc_now_iso(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="improvement-receiver",
        description="Forced-command stdin receiver for sanitized CU2 telemetry v1 batches.",
    )
    parser.add_argument(
        "--host",
        required=True,
        help="Fixed pseudonymous host identity bound to this key (for example: bmbp).",
    )
    parser.add_argument(
        "--inbox-dir",
        type=Path,
        default=DEFAULT_INBOX_DIR,
        help="Owner-only inbox directory where validated batches are persisted.",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=MAX_BATCH_BYTES,
        help=f"Maximum accepted stdin payload bytes (default: {MAX_BATCH_BYTES}).",
    )
    parser.add_argument(
        "--max-events",
        type=int,
        default=MAX_EVENTS_PER_BATCH,
        help=f"Maximum accepted events per batch (default: {MAX_EVENTS_PER_BATCH}).",
    )
    return parser


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_BAD_REQUEST

    if args.max_bytes < 1 or args.max_events < 1:
        _emit_json({"ok": False, "persisted": False, "error": "invalid_limits"})
        return EXIT_BAD_REQUEST

    try:
        raw = sys.stdin.buffer.read(args.max_bytes + 1)
        ack = receive_batch_bytes(
            raw,
            host=args.host,
            inbox_dir=args.inbox_dir,
            max_bytes=args.max_bytes,
            max_events=args.max_events,
            check_ssh_original_command=True,
        )
    except ReceiverError as exc:
        _emit_json(
            {
                "ok": False,
                "persisted": False,
                "error": exc.code,
                "reason": exc.message[:200],
            }
        )
        return exc.exit_code
    except Exception:
        _emit_json({"ok": False, "persisted": False, "error": "internal_error"})
        return EXIT_STORAGE_ERROR

    _emit_json(ack)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
