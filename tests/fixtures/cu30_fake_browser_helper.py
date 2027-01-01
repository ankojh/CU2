#!/usr/bin/env python3
"""Scriptable fake browser_child helper for testing Swift BrowserSplitChild."""

from __future__ import annotations

import json
import os
import signal
import sys
import time


def emit_raw(data: bytes) -> None:
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def emit(obj: dict[str, object]) -> None:
    emit_raw((json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8"))


def emit_verified(goal_id: str, origin: str) -> None:
    emit(
        {
            "version": 1,
            "type": "finished",
            "goal_id": goal_id,
            "status": "verified",
            "error_code": None,
            "profile_clean": True,
            "facts": [
                {
                    "name": "total",
                    "type": "short_text",
                    "value": "USD 29.00",
                    "source": origin,
                    "check_id": "catalog_reader.offer",
                    "evidence_ref": "catalog:shop-a:1:r1",
                    "observed_ns": 100,
                }
            ],
        }
    )


def main() -> int:
    mode = sys.argv[1] if len(sys.argv) > 1 else "verified"
    raw_job = sys.stdin.buffer.readline()
    if not raw_job:
        return 1
    job = json.loads(raw_job.decode("utf-8"))
    goal_id = job["goal_id"]
    origin = job["origin"]

    if mode == "ignore_stop":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        time.sleep(30.0)
        return 0

    if mode == "slow_stop":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        line = sys.stdin.buffer.readline()
        if line:
            cmd = json.loads(line.decode("utf-8"))
            if cmd.get("command") == "stop":
                emit(
                    {
                        "version": 1,
                        "type": "finished",
                        "goal_id": goal_id,
                        "status": "cancelled",
                        "error_code": "cancelled",
                        "profile_clean": True,
                        "facts": [],
                    }
                )
                return 0
        return 1

    if mode == "slow_cleanup":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        sys.stdin.buffer.readline()
        time.sleep(0.4)
        with open(sys.argv[2], "w", encoding="utf-8") as marker:
            marker.write("clean")
        return 0

    if mode == "verified_after_stop":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        sys.stdin.buffer.readline()
        emit_verified(goal_id, origin)
        return 0

    if mode == "bad_line_then_verified":
        emit({"version": 1, "type": "started", "goal_id": goal_id, "extra": "bad"})
        emit(
            {
                "version": 1,
                "type": "finished",
                "goal_id": goal_id,
                "status": "verified",
                "error_code": None,
                "profile_clean": True,
                "facts": [],
            }
        )
        return 0

    if mode == "pause_resume":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        saw_pause = False
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                return 1
            cmd = json.loads(line.decode("utf-8"))
            if cmd.get("command") == "pause":
                saw_pause = True
                emit({"version": 1, "type": "paused", "goal_id": goal_id})
            elif cmd.get("command") == "resume" and saw_pause:
                emit({"version": 1, "type": "started", "goal_id": goal_id})
                emit(
                    {
                        "version": 1,
                        "type": "finished",
                        "goal_id": goal_id,
                        "status": "verified",
                        "error_code": None,
                        "profile_clean": True,
                        "facts": [
                            {
                                "name": "total",
                                "type": "short_text",
                                "value": "USD 29.00",
                                "source": origin,
                                "check_id": "catalog_reader.offer",
                                "evidence_ref": "catalog:shop-a:1:r1",
                                "observed_ns": 100,
                            }
                        ],
                    }
                )
                return 0

    if mode == "chunked_utf8":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        msg = json.dumps(
            {
                "version": 1,
                "type": "finished",
                "goal_id": goal_id,
                "status": "verified",
                "error_code": None,
                "profile_clean": True,
                "facts": [
                    {
                        "name": "note",
                        "type": "short_text",
                        "value": "café €29",
                        "source": origin,
                        "check_id": "catalog_reader.offer",
                        "evidence_ref": "catalog:shop-a:1:r1",
                        "observed_ns": 100,
                    }
                ],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        # Split strictly inside multi-byte UTF-8 characters.
        for i in range(0, len(msg), 3):
            emit_raw(msg[i : i + 3])
            time.sleep(0.005)
        emit_raw(b"\n")
        return 0

    if mode == "stderr_flood":
        # Must be read and dropped without blocking or leaking.
        sys.stderr.buffer.write(b"SECRET_PAGE_TEXT " * 10_000)
        sys.stderr.buffer.flush()
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        emit(
            {
                "version": 1,
                "type": "finished",
                "goal_id": goal_id,
                "status": "verified",
                "error_code": None,
                "profile_clean": True,
                "facts": [],
            }
        )
        return 0

    if mode == "eof_before_finished":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        emit_raw(b'{"version":1,"type":"fin')
        return 0

    if mode == "crash":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        os._exit(9)

    if mode == "invalid_json":
        emit_raw(b"{not-json}\n")
        return 0

    if mode == "duplicate_key":
        emit_raw(f'{{"version":1,"version":1,"type":"started","goal_id":"{goal_id}"}}\n'.encode())
        return 0

    if mode == "line_too_long":
        emit_raw(b"x" * 20_000 + b"\n")
        return 0

    if mode == "unknown_version":
        emit({"version": 99, "type": "started", "goal_id": goal_id})
        return 0

    if mode == "unknown_key":
        emit({"version": 1, "type": "started", "goal_id": goal_id, "extra": "bad"})
        return 0

    if mode == "wrong_goal_id":
        emit({"version": 1, "type": "started", "goal_id": "b" if goal_id == "a" else "a"})
        return 0

    if mode == "duplicate_finished":
        fin = {
            "version": 1,
            "type": "finished",
            "goal_id": goal_id,
            "status": "verified",
            "error_code": None,
            "profile_clean": True,
            "facts": [],
        }
        emit(fin)
        emit(fin)
        time.sleep(0.2)
        return 0

    if mode == "bad_fact":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        emit(
            {
                "version": 1,
                "type": "finished",
                "goal_id": goal_id,
                "status": "verified",
                "error_code": None,
                "profile_clean": True,
                "facts": [
                    {
                        "name": "total",
                        "type": "number",
                        "value": "not-a-number",
                        "source": origin,
                        "check_id": "c1",
                        "evidence_ref": "e1",
                        "observed_ns": 100,
                    }
                ],
            }
        )
        return 0

    if mode == "missing_fact":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        emit(
            {
                "version": 1,
                "type": "finished",
                "goal_id": goal_id,
                "status": "verified",
                "error_code": None,
                "profile_clean": True,
                "facts": [],
            }
        )
        return 0

    if mode == "unexpected_facts_on_fail":
        emit({"version": 1, "type": "started", "goal_id": goal_id})
        emit(
            {
                "version": 1,
                "type": "finished",
                "goal_id": goal_id,
                "status": "failed",
                "error_code": "boom",
                "profile_clean": True,
                "facts": [
                    {
                        "name": "total",
                        "type": "short_text",
                        "value": "USD 0.00",
                        "source": origin,
                        "check_id": "c1",
                        "evidence_ref": "e1",
                        "observed_ns": 100,
                    }
                ],
            }
        )
        return 0

    # Default: verified.
    emit({"version": 1, "type": "started", "goal_id": goal_id})
    emit_verified(goal_id, origin)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
