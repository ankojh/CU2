"""Offline sender/receiver tests for the CU2 improvement telemetry (ticket section 4)."""

from __future__ import annotations

import configparser
import io
import json
import os
import plistlib
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from deskagent.improvement import digest, receiver, schema, sender
from deskagent.improvement.receiver import ReceiverError, receive_batch_bytes
from deskagent.improvement.schema import SchemaValidationError
from deskagent.improvement.sender import SenderConfig, SenderRunResult, run_sender_once
from deskagent.improvement.store import ImprovementStore

SALT = b"s" * 32
REPO = Path(__file__).resolve().parents[2]

SECRETS = (
    "https://internal.example.com/x?q=1",
    "/Users/alice/Documents/plan.txt",
    "alice@example.com",
    "sk-SYNTHETIC0123456789",
    "ghp_SYNTHETICabcdef",
    "Bearer abc.def.ghi",
    "line1\nline2\x07",
)


def raw(event: str = "run_start", at: float = 1.0, run: str = "run-a", **extra: Any) -> str:
    if event == "run_start":
        extra = {"origin": "user", **extra}
    return json.dumps({"event": event, "at": at, "run": run, **extra}) + "\n"


def sanitize(payload: dict[str, Any], seq: int = 1) -> dict[str, Any]:
    return schema.sanitize_raw_event(
        {"origin": "user", **payload},
        host_id="bmbp",
        id_salt=SALT,
        seq=seq,
        file_hash="f",
        line_offset=seq,
    )


def batch_bytes(
    *,
    host: str = "bmbp",
    batch_id: str = "a" * 32,
    events: list[dict[str, Any]] | None = None,
    health: dict[str, int] | None = None,
) -> bytes:
    batch = {
        "v": 1,
        "format": schema.BATCH_FORMAT_V1,
        "batch_id": batch_id,
        "host": host,
        "source_rev": "unknown",
        "created_at": "2027-01-01T00:00:00Z",
        "events": events if events is not None else [sanitize({"event": "run_start", "at": 1})],
        "health": health or {},
    }
    return json.dumps(batch).encode()


def config(root: Path, **kwargs: Any) -> SenderConfig:
    (root / "runs").mkdir(parents=True, exist_ok=True)
    kwargs.setdefault("host", "bmbp")
    kwargs.setdefault("inbox_dir", root / "inbox")
    return SenderConfig(runs_dir=root / "runs", state_dir=root / "state", **kwargs)


def write(cfg: SenderConfig, name: str, text: str, mode: str = "a") -> Path:
    path = cfg.runs_dir / name
    with path.open(mode, encoding="utf-8") as handle:
        handle.write(text)
    return path


def inbox_events(inbox: Path, host: str = "bmbp") -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for path in sorted((inbox / host).glob("*.json")):
        events.extend(json.loads(path.read_text())["events"])
    return sorted(events, key=lambda e: int(e["seq"]))


def failing_transport(data: bytes, cfg: SenderConfig) -> dict[str, Any]:
    raise RuntimeError("offline")


def good_transport(inbox: Path) -> Any:
    def send(data: bytes, cfg: SenderConfig) -> dict[str, Any]:
        return receive_batch_bytes(
            data, host=cfg.host, inbox_dir=inbox, check_ssh_original_command=False
        )

    return send


# --- schema -----------------------------------------------------------------


def test_sanitize_drops_content_and_synthetic_secrets() -> None:
    payload: dict[str, Any] = {
        "event": "action_end",
        "at": 2.0,
        "run": SECRETS[0],
        "id": SECRETS[1],
    }
    for index, key in enumerate(sorted(schema.FORBIDDEN_CONTENT_KEYS)):
        payload[key] = SECRETS[index % len(SECRETS)]
    # Arbitrary content under permitted keys must be bucketed or dropped too.
    for key in ("outcome", "reason", "code", "error_code", "route", "source", "model", "tool"):
        payload[key] = SECRETS[3]
    payload["worker"] = SECRETS[2]
    payload["attempts"] = SECRETS[4]
    payload["ok"] = SECRETS[5]
    event = sanitize(payload)
    serialized = json.dumps(event)
    for secret in (*SECRETS, "SYNTHETIC", "alice", "internal.example"):
        assert secret not in serialized
    assert event["tool"] == "other"
    assert "metrics" not in event and "flags" not in event
    assert not set(event) & schema.FORBIDDEN_CONTENT_KEYS


def test_unknown_event_and_tool_use_safe_buckets() -> None:
    event = sanitize({"event": "evil /home/x", "at": 1, "tool": "rm -rf"})
    assert (event["event"], event["event_bucket"]) == ("unknown_event", "unknown")
    assert (event["tool"], event["tool_family"]) == ("other", "other")


@pytest.mark.parametrize(
    "mutation",
    [
        {"prompt": "x"},
        {"extra": 1},
        {"outcome": SECRETS[0]},
        {"metrics": {"duration_ms": float("inf")}},
        {"metrics": {"duration_ms": -1}},
        {"metrics": {"secret_metric": 1}},
        {"flags": {"ok": 1}},
        {"run": "raw-run-name"},
        {"host": "other-host"},
    ],
)
def test_validator_rejects_unsafe_events(mutation: dict[str, Any]) -> None:
    event = sanitize({"event": "run_start", "at": 1}) | mutation
    with pytest.raises(SchemaValidationError):
        schema.validate_v1_event(event, expected_host="bmbp")


@pytest.mark.parametrize(
    "payload",
    [
        b"{not json",
        b'{"a":1,"a":2}',
        b'{"a":"\x00"}',
        b'{"a":NaN}',
        b'{"a":Infinity}',
        b'{"a":-Infinity}',
        b"\xff\xfe",
        b'{"a":"' + b"x" * 200 + b'"}',
    ],
)
def test_strict_json_rejects(payload: bytes) -> None:
    with pytest.raises(SchemaValidationError):
        schema.parse_strict_json_bytes(payload, max_bytes=100)


# --- receiver ---------------------------------------------------------------


def run_receiver_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    data: bytes,
    args: list[str],
) -> tuple[int, dict[str, Any]]:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    code = receiver.main(args)
    return code, json.loads(capsys.readouterr().out)


def test_receiver_cli_binds_host_and_rejects_remote_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--host", "bmbp", "--inbox-dir", str(tmp_path / "in")]
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)
    code, ack = run_receiver_cli(monkeypatch, capsys, batch_bytes(host="intruder"), args)
    assert (code, ack["persisted"]) == (receiver.EXIT_BAD_REQUEST, False)

    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "cat /etc/passwd")
    code, ack = run_receiver_cli(monkeypatch, capsys, batch_bytes(), args)
    assert (code, ack["error"]) == (receiver.EXIT_BAD_REQUEST, "command_rejected")
    assert not (tmp_path / "in").exists()


def test_receiver_cli_caps_stdin_before_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SSH_ORIGINAL_COMMAND", raising=False)
    stream = io.BytesIO(b"{" * 10_000)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(stream))
    code = receiver.main(["--host", "bmbp", "--inbox-dir", str(tmp_path), "--max-bytes", "64"])
    assert code == receiver.EXIT_BAD_REQUEST
    assert json.loads(capsys.readouterr().out)["error"] == "payload_too_large"
    assert stream.tell() <= 10_000
    assert list(tmp_path.iterdir()) == []


def test_receiver_persists_privately_before_ack_and_replays(tmp_path: Path) -> None:
    inbox = tmp_path / "in"
    ack = receive_batch_bytes(batch_bytes(), host="bmbp", inbox_dir=inbox)
    target = inbox / "bmbp" / f"{'a' * 32}.json"
    assert ack["persisted"] and not ack["duplicate"] and target.is_file()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    stored = target.read_bytes()

    # Identical bytes: the captured_at inside the event must not be regenerated.
    replay = receive_batch_bytes(stored, host="bmbp", inbox_dir=inbox)
    assert replay["duplicate"] is True
    with pytest.raises(ReceiverError) as conflict:
        receive_batch_bytes(batch_bytes(health={"gaps": 9}), host="bmbp", inbox_dir=inbox)
    assert conflict.value.code == "batch_id_conflict"
    assert target.read_bytes() == stored


def test_receiver_does_not_ack_when_persistence_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(path: Path, data: bytes) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(receiver, "atomic_write_private", boom)
    with pytest.raises(ReceiverError) as failure:
        receive_batch_bytes(batch_bytes(), host="bmbp", inbox_dir=tmp_path)
    assert failure.value.code == "storage_error"


def test_receiver_rejects_symlinks(tmp_path: Path) -> None:
    outside = tmp_path / "outside.json"
    outside.write_text("keep")
    (tmp_path / "in" / "bmbp").mkdir(parents=True)
    (tmp_path / "in" / "bmbp" / f"{'a' * 32}.json").symlink_to(outside)
    with pytest.raises(ReceiverError):
        receive_batch_bytes(batch_bytes(), host="bmbp", inbox_dir=tmp_path / "in")
    assert outside.read_text() == "keep"

    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "in2").mkdir()
    (tmp_path / "in2" / "bmbp").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ReceiverError):
        receive_batch_bytes(batch_bytes(), host="bmbp", inbox_dir=tmp_path / "in2")
    assert list((tmp_path / "elsewhere").iterdir()) == []


def test_standalone_receiver_script(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("SSH_ORIGINAL_COMMAND", "PYTHONPATH")}
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "improvement_receiver.py"),
            "--host",
            "bmbp",
            "--inbox-dir",
            str(tmp_path / "in"),
        ],
        input=batch_bytes(),
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["persisted"] is True


# --- sender -----------------------------------------------------------------


def test_incremental_tail_partial_line_and_restart(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    write(cfg, "a.jsonl", raw() + '{"event":"result","at":2,')
    assert run_sender_once(cfg).new_events == 1
    assert run_sender_once(cfg).new_events == 0
    write(cfg, "a.jsonl", '"run":"run-a"}\n')
    assert run_sender_once(cfg).new_events == 1
    assert run_sender_once(cfg).new_events == 0
    events = inbox_events(tmp_path / "inbox")
    assert [e["event"] for e in events] == ["run_start", "result"]
    assert [e["seq"] for e in events] == [1, 2]
    assert events[1]["t_rel_ms"] == 1000.0


def test_replacement_truncation_and_pruning(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    path = write(cfg, "a.jsonl", raw() + raw("result", 2))
    run_sender_once(cfg)

    replacement = tmp_path / "new"
    replacement.write_text(raw(run="run-b", at=5), encoding="utf-8")
    os.replace(replacement, path)
    result = run_sender_once(cfg)
    assert (result.new_events, result.replaced_files) == (1, 1)

    path.write_text(raw(run="c", at=6), encoding="utf-8")  # same inode, shorter
    result = run_sender_once(cfg)
    assert result.new_events == 1 and result.gaps == 1

    path.unlink()
    result = run_sender_once(cfg)
    assert result.pruned_files == 1
    assert sender.sender_status(cfg.state_dir)["tracked_files"] == 0


def test_fifty_file_pruning_is_tracked(tmp_path: Path) -> None:
    cfg = config(tmp_path, backfill_files=100)
    for index in range(50):
        write(cfg, f"{index:02d}.jsonl", raw(run=f"r{index}") + raw("result", 2, f"r{index}"))
    assert run_sender_once(cfg).new_events == 100
    for index in range(10):
        (cfg.runs_dir / f"{index:02d}.jsonl").unlink()
    result = run_sender_once(cfg)
    assert (result.pruned_files, result.gaps, result.new_events) == (10, 0, 0)


def test_concurrent_worker_files(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    write(cfg, "w1.jsonl", raw(worker="one"))
    write(cfg, "w2.jsonl", raw(worker="two"))
    run_sender_once(cfg)
    write(cfg, "w2.jsonl", raw("result", 3, worker="two"))
    write(cfg, "w1.jsonl", raw("result", 2, worker="one"))
    run_sender_once(cfg)
    events = inbox_events(tmp_path / "inbox")
    assert len({e["event_key"] for e in events}) == 4
    assert len({e["worker"] for e in events}) == 2
    assert len({e["run"] for e in events}) == 1


def test_bounded_initial_line_backfill(tmp_path: Path) -> None:
    cfg = config(tmp_path, backfill_lines=2)
    write(cfg, "a.jsonl", raw() + raw("engine_ready", 2) + raw("scene_ready", 3) + raw("result", 4))
    result = run_sender_once(cfg)
    assert (result.new_events, result.backfill_truncated) == (3, 2)
    events = inbox_events(tmp_path / "inbox")
    assert [e["event"] for e in events] == ["run_start", "scene_ready", "result"]
    assert events[-1]["t_rel_ms"] == 3000.0


def test_bounded_initial_file_backfill_first_cycle(tmp_path: Path) -> None:
    cfg = config(tmp_path, backfill_files=2)
    for index in range(5):
        write(cfg, f"{index}.jsonl", raw(run=f"r{index}"))
    result = run_sender_once(cfg)
    assert (result.new_events, result.backfill_truncated) == (2, 3)


def test_files_skipped_by_backfill_stay_skipped_until_appended(tmp_path: Path) -> None:
    cfg = config(tmp_path, backfill_files=2)
    for index in range(5):
        origin = "test" if index == 1 else "user"
        os.utime(write(cfg, f"{index}.jsonl", raw(run=f"r{index}", origin=origin)), (index, index))
    assert [run_sender_once(cfg).new_events for _ in range(3)] == [2, 0, 0]
    write(cfg, "0.jsonl", raw("result", run="r0", at=2, outcome="done"))
    write(cfg, "1.jsonl", raw("result", run="r1", at=2, outcome="done"))
    result = run_sender_once(cfg)
    assert (result.new_events, result.pruned_files) == (2, 0)
    assert result.skipped_by_origin["test"] == 1
    assert result.skipped_by_origin["missing"] == 0
    events = inbox_events(tmp_path / "inbox")
    assert [(e["event"], e["origin"], e["t_rel_ms"]) for e in events if e["event"] == "result"] == [
        ("result", "user", 1000.0)
    ]


def test_missing_runs_dir_does_not_consume_the_initial_backfill(tmp_path: Path) -> None:
    cfg = config(tmp_path, backfill_files=2)
    cfg.runs_dir.rmdir()
    first = run_sender_once(cfg)
    assert (first.new_events, first.gaps) == (0, 1)
    assert sender.sender_status(cfg.state_dir)["backfill_done"] is False
    cfg.runs_dir.mkdir()
    for index in range(5):
        write(cfg, f"{index}.jsonl", raw(run=f"r{index}"))
    later = [run_sender_once(cfg).new_events for _ in range(3)]
    assert [first.new_events, *later] == [0, 2, 0, 0]


def test_initial_backfill_is_bounded_by_bytes(tmp_path: Path) -> None:
    assert sender.INITIAL_BACKFILL_MAX_BYTES == 256 * 1024
    line = raw("engine_ready", 2)
    cfg = config(tmp_path, backfill_max_bytes=len(line) * 2 + 5)
    write(cfg, "a.jsonl", raw() + line * 10)
    result = run_sender_once(cfg)
    assert (result.new_events, result.malformed) == (3, 0)
    assert result.backfill_truncated >= 1
    assert [e["event"] for e in inbox_events(tmp_path / "inbox")] == [
        "run_start",
        "engine_ready",
        "engine_ready",
    ]
    assert run_sender_once(cfg).new_events == 0
    write(cfg, "a.jsonl", line)
    assert run_sender_once(cfg).new_events == 1


def test_incremental_reads_are_bounded_and_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert sender.MAX_INCREMENTAL_READ_BYTES == 4 * 1024 * 1024
    line = raw("engine_ready", 2)
    cfg = config(tmp_path)
    write(cfg, "a.jsonl", raw())
    run_sender_once(cfg)
    monkeypatch.setattr(sender, "MAX_INCREMENTAL_READ_BYTES", len(line) * 2 + 5)
    write(cfg, "a.jsonl", line * 5)
    assert [run_sender_once(cfg).new_events for _ in range(4)] == [2, 2, 1, 0]


def test_oversized_line_does_not_stall_tailing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path)
    write(cfg, "a.jsonl", raw())
    run_sender_once(cfg)
    monkeypatch.setattr(sender, "MAX_INCREMENTAL_READ_BYTES", 256)
    write(cfg, "a.jsonl", "x" * 1000 + "\n" + raw("result", 2))
    assert sum(run_sender_once(cfg).new_events for _ in range(10)) == 1


def test_self_activity_is_excluded(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    write(
        cfg,
        "a.jsonl",
        raw() + raw(improvement_self=True) + raw(source="improvement_loop") + raw("result", 2),
    )
    assert run_sender_once(cfg).new_events == 2


def test_malformed_lines_and_secrets_never_reach_the_inbox(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    write(
        cfg,
        "a.jsonl",
        "garbage\n"
        + '{"event":"run_start","event":"result","at":1}\n'
        + '{"event":"run_start","at":NaN}\n'
        + '{"event":"run_start","origin":"user","at":1e999}\n'
        + raw(prompt=SECRETS[3], url=SECRETS[0], app=SECRETS[1], tool="evil-tool", attempts=-1),
    )
    result = run_sender_once(cfg)
    assert (result.new_events, result.malformed) == (1, 4)
    blob = "".join(p.read_text() for p in (tmp_path / "inbox" / "bmbp").iterdir())
    for secret in ("SYNTHETIC", "alice", "internal.example", "evil-tool"):
        assert secret not in blob


@pytest.mark.parametrize(
    "line",
    [
        '{"event":"run_start","origin":"user","at":1' + "0" * 400 + "}\n",
        '{"event":"run_start","origin":"user","at":1,"attempts":1' + "0" * 400 + "}\n",
        "[" * 30_000 + "]" * 30_000 + "\n",
    ],
    ids=["huge-at", "huge-metric", "deep-nesting"],
)
def test_hostile_line_is_counted_not_fatal(tmp_path: Path, line: str) -> None:
    cfg = config(tmp_path)
    write(cfg, "a.jsonl", line + raw())
    result = run_sender_once(cfg)
    assert (result.new_events, result.malformed) == (1, 1)


def test_offline_backoff_and_force_retry(tmp_path: Path) -> None:
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini", backoff_base_s=10, backoff_max_s=15)
    write(cfg, "a.jsonl", raw())
    attempts: list[int] = []

    def offline(data: bytes, _: SenderConfig) -> dict[str, Any]:
        attempts.append(1)
        raise RuntimeError("offline")

    def at(now: float, active: SenderConfig = cfg) -> SenderRunResult:
        return run_sender_once(active, now_s=lambda: now, ssh_transport=offline)

    assert (at(1000).ok, len(attempts)) == (False, 1)
    assert at(1009).deferred_backoff and len(attempts) == 1
    at(1010)
    assert len(attempts) == 2
    assert sender.sender_status(cfg.state_dir)["retry"]["next_attempt_at"] == 1025.0  # capped
    forced = config(tmp_path, mode="ssh", ssh_alias="mini", force_retry=True)
    assert not at(1011, forced).deferred_backoff and len(attempts) == 3

    result = run_sender_once(
        forced, now_s=lambda: 1012, ssh_transport=good_transport(tmp_path / "inbox")
    )
    assert (result.ok, result.sent_batches, result.pending_outbox) == (True, 1, 0)


def test_lost_ack_replay_is_idempotent(tmp_path: Path) -> None:
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini", force_retry=True)
    write(cfg, "a.jsonl", raw())
    deliver = good_transport(tmp_path / "inbox")

    def lose_ack(data: bytes, active: SenderConfig) -> dict[str, Any]:
        deliver(data, active)
        raise RuntimeError("connection_lost")

    assert run_sender_once(cfg, ssh_transport=lose_ack).pending_outbox == 1
    result = run_sender_once(cfg, ssh_transport=deliver)
    assert (result.duplicate_batches, result.pending_outbox) == (1, 0)
    assert len(inbox_events(tmp_path / "inbox")) == 1


def test_mismatched_ack_keeps_batch_queued(tmp_path: Path) -> None:
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini")
    write(cfg, "a.jsonl", raw())
    result = run_sender_once(
        cfg, ssh_transport=lambda d, c: {"ok": True, "persisted": True, "host": "bmbp"}
    )
    assert (result.ok, result.pending_outbox, result.last_error) == (
        False,
        1,
        "receiver_ack_mismatch",
    )


def test_bounded_outbox_surfaces_overflow_to_the_store(tmp_path: Path) -> None:
    cfg = config(
        tmp_path,
        mode="ssh",
        ssh_alias="mini",
        max_outbox_batches=1,
        max_events_per_batch=1,
        force_retry=True,
    )
    write(cfg, "a.jsonl", raw() + raw("engine_ready", 2) + raw("result", 3))
    result = run_sender_once(cfg, ssh_transport=failing_transport)
    assert (result.pending_outbox, result.dropped_overflow, result.new_events) == (1, 0, 1)

    deliver = good_transport(tmp_path / "inbox")
    run_sender_once(cfg, ssh_transport=deliver)
    write(cfg, "a.jsonl", raw("interrupt", 4))
    run_sender_once(cfg, ssh_transport=deliver)
    run_sender_once(cfg, ssh_transport=deliver)
    assert [e["event"] for e in inbox_events(tmp_path / "inbox")] == [
        "run_start",
        "engine_ready",
        "result",
        "interrupt",
    ]
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        store.ingest_inbox(tmp_path / "inbox")
        assert store.list_health()[0]["dropped_overflow"] == 0


def test_two_hosts_and_late_batches_keep_exact_counts(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    for host in ("bmbp", "mini2"):
        cfg = config(tmp_path / host, host=host, inbox_dir=inbox)
        write(cfg, "a.jsonl", raw() + raw("result", 2))
        assert run_sender_once(cfg).ok

    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        assert store.ingest_inbox(inbox).events_inserted == 4
        for batch_id, gaps in (("b" * 32, 5), ("c" * 32, 1)):
            late = sanitize({"event": "engine_ready", "at": 1.5}, seq=int(gaps) + 10)
            receive_batch_bytes(
                batch_bytes(batch_id=batch_id, events=[late], health={"gaps": gaps}),
                host="bmbp",
                inbox_dir=inbox,
            )
            store.ingest_inbox(inbox)
        health = {row["host"]: row for row in store.list_health()}
        assert (health["bmbp"]["gaps"], health["mini2"]["gaps"]) == (5, 0)
        assert (health["bmbp"]["total_events"], health["mini2"]["total_events"]) == (4, 2)
        assert store.get_summary_counts()["events"] == 6
        assert store.ingest_inbox(inbox).batches_seen == 0


def test_conflicting_batch_is_quarantined_after_ingest(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    receive_batch_bytes(batch_bytes(), host="bmbp", inbox_dir=inbox)
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        store.ingest_inbox(inbox)
        receive_batch_bytes(batch_bytes(health={"gaps": 1}), host="bmbp", inbox_dir=inbox)
        assert store.ingest_inbox(inbox).batches_invalid == 1
        assert store.ingest_inbox(inbox).batches_invalid == 0


def test_oversized_generation_does_not_poison_ingest(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    write(cfg, "a.jsonl", raw(generation=10**30))
    run_sender_once(cfg)
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        store.ingest_inbox(tmp_path / "inbox")


def test_ssh_command_is_hardened(tmp_path: Path) -> None:
    cfg = config(
        tmp_path,
        mode="ssh",
        ssh_alias="mini",
        ssh_config=tmp_path / "cfg",
        known_hosts=tmp_path / "kh",
        identity_file=tmp_path / "key",
    )
    command = sender.build_ssh_command(cfg)
    for option in (
        "BatchMode=yes",
        "StrictHostKeyChecking=yes",
        "ClearAllForwardings=yes",
        "ForwardAgent=no",
        "ForwardX11=no",
        "RequestTTY=no",
        "IdentitiesOnly=yes",
        f"UserKnownHostsFile={tmp_path / 'kh'}",
    ):
        assert command[command.index(option) - 1] == "-o"
    assert command[command.index("-F") + 1] == str(tmp_path / "cfg")
    assert command[command.index("-i") + 1] == str(tmp_path / "key")
    assert command[-2:] == ["--", "mini"]  # no remote command

    bare = sender.build_ssh_command(config(tmp_path, ssh_alias="mini"))
    assert "-F" not in bare and "-i" not in bare
    for alias in (None, "-oProxyCommand=x", "a\x00b"):
        with pytest.raises(ValueError):
            sender.build_ssh_command(config(tmp_path, ssh_alias=alias))


def test_file_mode_end_to_end_into_store(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    write(cfg, "2027-01-01-abc.jsonl", raw() + raw("change_verified", 1.5) + raw("result", 2))
    argv = ["--host", "bmbp", "--runs-dir", str(cfg.runs_dir), "--state-dir", str(cfg.state_dir)]
    assert sender.main([*argv, "--mode", "file", "--inbox-dir", str(tmp_path / "inbox")]) == 0
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        assert store.ingest_inbox(tmp_path / "inbox").events_inserted == 3
        assert store.get_summary_counts()["processed_batches"] == 1
    for path in cfg.state_dir.rglob("*"):
        assert stat.S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600)


# --- Swift scene cache contract -----------------------------------------------


def swift(name: str) -> str:
    return (REPO / "mac" / "DeskAgent" / name).read_text(encoding="utf-8")


def swift_scene_reasons() -> set[str]:
    source = swift("SceneReader.swift")
    enum = source.split("enum SceneInvalidationReason: String {", 1)[1].split("}", 1)[0]
    literals = re.findall(r'onCacheEvent\?\("\w+", "(\w+)"', source)
    assignment = next(line for line in source.splitlines() if "let missReason = " in line)
    misses = re.findall(r'"(\w+)"', assignment)
    return {*re.findall(r'= "(\w+)"', enum), *literals, *misses}


SCENE_REASONS = (
    "read_only_hit",
    "coalesced",
    "absent",
    "expired",
    "focus_change",
    "move",
    "mutation",
    "exclusion",
    "wake",
    "takeover",
    "stop",
    "display_change",
    "space_change",
)


def test_swift_emits_exactly_the_expected_scene_reasons() -> None:
    assert swift_scene_reasons() == set(SCENE_REASONS)


@pytest.mark.parametrize("outcome", ["hit", "miss", "invalidation"])
@pytest.mark.parametrize("reason", SCENE_REASONS)
def test_scene_cache_event_survives_sanitizing(outcome: str, reason: str) -> None:
    event = sanitize(
        {
            "event": "cache_event",
            "at": 2.0,
            "tool": "scene_cache",
            "cache_outcome": outcome,
            "reason": reason,
            "duration_ms": 1.5,
            "work_avoided": 1,
        }
    )
    assert (event["event"], event["tool"]) == ("cache_event", "scene_cache")
    assert (event["cache_outcome"], event["reason"]) == (outcome, reason)
    assert event["metrics"] == {"duration_ms": 1.5, "work_avoided": 1}


def test_swift_scene_cache_wiring_and_limits() -> None:
    reader = swift("SceneReader.swift")
    assert "func sceneCache(" in swift("RunLog.swift")
    wiring = swift("PromptAgent.swift").split("sceneReader.onCacheEvent", 1)[1][:250]
    assert "[weak self]" in wiring and "self?.log.sceneCache(" in wiring
    invalidate = reader.split("func invalidate(reason: SceneInvalidationReason) {", 1)[1]
    assert "let hadState = !cache.isEmpty || !inFlight.isEmpty || lastTarget != nil" in invalidate
    assert invalidate.index("let hadState") < invalidate.index("cache.removeAll()")
    assert re.search(r"if hadState \{\s*cacheInvalidations \+= 1\s*onCacheEvent", invalidate)
    for token in (
        "static let maxAge: TimeInterval = 1\n",
        "static let maxEntries = 16\n",
        "static let budget: TimeInterval = 0.150\n",
        "env.isExcluded(snapshot) || Self.isExcludedTarget(",
        "env.isExcluded(current) || Self.isExcludedTarget(",
        "if requiresExplicitScope || grantedScope != nil {",
    ):
        assert token in reader, token


# --- batching, per-run revision and transport error redaction -----------------


def outbox_batches(cfg: SenderConfig) -> list[bytes]:
    return [p.read_bytes() for p in sorted((cfg.state_dir / "outbox").glob("*.json"))]


def queued_revisions(cfg: SenderConfig) -> list[str]:
    """Return each queued batch's revision after checking its events all match it."""
    revisions = []
    for data in outbox_batches(cfg):
        batch = json.loads(data)
        assert {e["source_rev"] for e in batch["events"]} == {batch["source_rev"]}
        revisions.append(str(batch["source_rev"]))
    return revisions


def test_batches_split_by_run_revision(tmp_path: Path) -> None:
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini", source_rev="ccccccc")
    starts: list[dict[str, Any]] = [
        {"source_rev": "aaaaaaa"},
        {"source_rev": "unknown"},
        {"source_rev": "not a rev"},
        {},
        {"source_rev": "bbbbbbb"},
    ]
    for index, extra in enumerate(starts):
        name = f"r{index}"
        path = write(cfg, f"{name}.jsonl", raw(run=name, **extra) + raw("result", 2, name))
        os.utime(path, (index, index))
    run_sender_once(cfg, ssh_transport=failing_transport)
    # "unknown", invalid and missing all fall back to the configured revision.
    assert queued_revisions(cfg) == ["aaaaaaa", "ccccccc", "bbbbbbb"]


def test_unknown_revision_without_a_configured_one(tmp_path: Path) -> None:
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini")
    write(cfg, "a.jsonl", raw(source_rev="unknown"))
    write(cfg, "b.jsonl", raw(run="b", source_rev=123))
    run_sender_once(cfg, ssh_transport=failing_transport)
    assert queued_revisions(cfg) == ["unknown"]


def test_appended_lines_inherit_the_run_revision(tmp_path: Path) -> None:
    cfg = config(tmp_path, source_rev="ccccccc")
    write(cfg, "a.jsonl", raw(source_rev="aaaaaaa"))
    run_sender_once(cfg)
    write(cfg, "a.jsonl", raw("engine_ready", 2))
    run_sender_once(cfg)
    write(cfg, "a.jsonl", raw("result", 3))
    run_sender_once(cfg)
    events = inbox_events(tmp_path / "inbox")
    assert [e["source_rev"] for e in events] == ["aaaaaaa"] * 3


def test_revision_survives_backfill_truncation(tmp_path: Path) -> None:
    cfg = config(tmp_path, source_rev="ccccccc", backfill_lines=1)
    write(cfg, "a.jsonl", raw(source_rev="aaaaaaa") + raw("result", 2))
    run_sender_once(cfg)
    assert [e["source_rev"] for e in inbox_events(tmp_path / "inbox")] == ["aaaaaaa", "aaaaaaa"]


def test_replaced_file_drops_the_previous_revision(tmp_path: Path) -> None:
    cfg = config(tmp_path, source_rev="ccccccc")
    path = write(cfg, "a.jsonl", raw(source_rev="aaaaaaa"))
    run_sender_once(cfg)
    replacement = tmp_path / "new"
    replacement.write_text(raw(at=2), encoding="utf-8")
    os.replace(replacement, path)
    run_sender_once(cfg)
    assert [e["source_rev"] for e in inbox_events(tmp_path / "inbox")] == ["aaaaaaa", "ccccccc"]


def test_byte_capped_batches_round_trip(tmp_path: Path) -> None:
    cap = 4_000
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini", max_batch_bytes=cap, force_retry=True)
    write(cfg, "a.jsonl", raw() + "".join(raw("engine_ready", n) for n in range(1, 100)))
    run_sender_once(cfg, ssh_transport=failing_transport)
    queued = outbox_batches(cfg)
    assert len(queued) > 1 and all(len(data) <= cap for data in queued)
    # Batches are filled, not cut early: no batch had room for another whole event.
    widest = max(len(json.dumps(e)) for data in queued for e in json.loads(data)["events"])
    assert all(len(data) > cap - widest for data in queued[:-1])

    result = run_sender_once(cfg, ssh_transport=good_transport(tmp_path / "inbox"))
    assert (result.sent_batches, result.pending_outbox, result.malformed) == (len(queued), 0, 0)
    assert [e["seq"] for e in inbox_events(tmp_path / "inbox")] == list(range(1, 101))


def test_batch_serialization_work_is_linear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini")
    write(cfg, "a.jsonl", raw() + "".join(raw("engine_ready", n) for n in range(1, 400)))
    real_dumps = json.dumps
    serialized: list[int] = []

    def counting_dumps(*args: Any, **kwargs: Any) -> str:
        text = real_dumps(*args, **kwargs)
        serialized.append(len(text))
        return text

    with monkeypatch.context() as patch:
        patch.setattr(json, "dumps", counting_dumps)
        run_sender_once(cfg, ssh_transport=failing_transport)
    (batch,) = outbox_batches(cfg)
    assert sum(serialized) < 5 * len(batch)


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (RuntimeError("alice@example.com /Users/alice/key"), "send_failed"),
        (RuntimeError("ssh_exit_255 alice@example.com"), "send_failed"),
        (OSError(2, "missing", "/Users/alice/key"), "send_failed"),
        (subprocess.TimeoutExpired(["ssh", "-i", "/Users/alice/key"], 30), "send_timeout"),
    ],
    ids=["runtime", "code-prefix", "os", "timeout"],
)
def test_transport_errors_leak_no_details(tmp_path: Path, error: Exception, code: str) -> None:
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini")
    write(cfg, "a.jsonl", raw())

    def explode(data: bytes, _: SenderConfig) -> dict[str, Any]:
        raise error

    result = run_sender_once(cfg, ssh_transport=explode)
    assert (result.ok, result.last_error) == (False, code)
    visible = json.dumps([result.to_dict(), sender.sender_status(cfg.state_dir)])
    stored = "".join(p.read_text() for p in cfg.state_dir.rglob("*.json"))
    assert "alice" not in visible + stored


# --- run origin (SI-1) ----------------------------------------------------------

NO_SKIPS = {"command": 0, "test": 0, "missing": 0, "invalid": 0, "unreadable": 0}
HEADERS = {
    "command": raw(origin="command"),
    "test": raw(origin="test"),
    "missing": '{"event":"run_start","at":1,"run":"run-a"}\n',
    "invalid": raw(origin="robot"),
    "unreadable": "{not json\n",
}


def skipped(cfg: SenderConfig, result: SenderRunResult) -> dict[str, int]:
    counts = result.to_dict()["skipped_by_origin"]
    assert counts == sender.sender_status(cfg.state_dir)["skipped_by_origin"]
    return dict(counts)


def test_only_user_runs_are_sent_and_each_skip_is_counted_once(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    starts = {
        "user": raw(),
        **{name: HEADERS[name] for name in ("command", "test", "missing", "invalid")},
        "number": raw(origin=123),
        "null": raw(origin=None),
        "no-start": raw("engine_ready"),
    }
    for name, start in starts.items():
        write(cfg, f"{name}.jsonl", start)
    first = run_sender_once(cfg)
    # Later parts of each file keep what its run_start said.
    for name in starts:
        write(cfg, f"{name}.jsonl", raw("result", 2))
    second = run_sender_once(cfg)

    assert (first.new_events, second.new_events) == (1, 1)
    events = inbox_events(tmp_path / "inbox")
    assert [(e["event"], e["origin"]) for e in events] == [
        ("run_start", "user"),
        ("result", "user"),
    ]
    expected = {"command": 1, "test": 1, "missing": 3, "invalid": 2, "unreadable": 0}
    assert skipped(cfg, first) == skipped(cfg, second) == expected


@pytest.mark.parametrize("window", ["lines", "bytes"])
@pytest.mark.parametrize("header", ["user", *HEADERS])
def test_origin_rule_holds_when_run_start_precedes_backfill(
    tmp_path: Path, window: str, header: str
) -> None:
    line = raw("engine_ready", 2)
    limit = (
        {"backfill_lines": 2} if window == "lines" else {"backfill_max_bytes": len(line) * 2 + 5}
    )
    cfg = config(tmp_path, **limit)
    write(cfg, "a.jsonl", HEADERS.get(header, raw()) + line * 10)
    first = run_sender_once(cfg)
    write(cfg, "a.jsonl", raw("result", 3))
    second = run_sender_once(cfg)

    sent = (3, 1) if header == "user" else (0, 0)
    assert (first.new_events, second.new_events) == sent
    if header == "user":
        events = inbox_events(tmp_path / "inbox")
        assert [e["event"] for e in events] == [
            "run_start",
            "engine_ready",
            "engine_ready",
            "result",
        ]
    assert {e["origin"] for e in inbox_events(tmp_path / "inbox")} <= {"user"}
    assert skipped(cfg, second) == NO_SKIPS | ({} if header == "user" else {header: 1})


def test_replaced_or_truncated_file_forgets_its_origin(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    path = write(cfg, "a.jsonl", raw(origin="command") + raw("result", 2))
    run_sender_once(cfg)

    replacement = tmp_path / "new"
    replacement.write_text(raw(origin="test") + raw("result", 2), encoding="utf-8")
    os.replace(replacement, path)
    result = run_sender_once(cfg)
    assert skipped(cfg, result) == NO_SKIPS | {"command": 1, "test": 1}

    path.write_text(raw(), encoding="utf-8")  # same inode, shorter
    assert run_sender_once(cfg).new_events == 1


def test_batch_queued_before_origins_existed_does_not_block_the_queue(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    outbox = cfg.state_dir / "outbox"
    outbox.mkdir(parents=True)
    (outbox / f"{1:012d}-{'a' * 32}.json").write_bytes(non_user_batch(None))
    write(cfg, "a.jsonl", raw())
    result = run_sender_once(cfg)
    assert (result.ok, result.sent_batches, result.pending_outbox) == (True, 1, 0)
    assert skipped(cfg, result) == NO_SKIPS | {"missing": 1}
    assert [e["origin"] for e in inbox_events(tmp_path / "inbox")] == ["user"]


def test_schema_origin_is_a_closed_enum() -> None:
    assert frozenset({"user", "command", "test"}) == schema.ALLOWED_ORIGINS
    event = sanitize({"event": "run_start", "at": 1})
    for origin in sorted(schema.ALLOWED_ORIGINS):
        schema.validate_v1_event(event | {"origin": origin}, expected_host="bmbp")
    for bad in ("robot", "", 1, True, ["user"]):
        with pytest.raises(SchemaValidationError):
            schema.validate_v1_event(event | {"origin": bad}, expected_host="bmbp")


def non_user_batch(origin: str | None) -> bytes:
    """A hand-made batch with one good event and one that is not the owner's."""
    good = sanitize({"event": "run_start", "at": 1})
    bad = sanitize({"event": "result", "at": 2}, seq=2)
    if origin is None:
        del bad["origin"]
    else:
        bad["origin"] = origin
    return batch_bytes(events=[good, bad])


@pytest.mark.parametrize("origin", ["command", "test", None])
def test_receiver_refuses_non_user_events(tmp_path: Path, origin: str | None) -> None:
    with pytest.raises(ReceiverError) as refused:
        receive_batch_bytes(non_user_batch(origin), host="bmbp", inbox_dir=tmp_path / "in")
    assert refused.value.code == "non_user_origin"
    assert not list((tmp_path / "in").rglob("*.json"))


@pytest.mark.parametrize("origin", ["command", "test", None])
def test_store_refuses_and_counts_non_user_events(tmp_path: Path, origin: str | None) -> None:
    (tmp_path / "inbox" / "bmbp").mkdir(parents=True)
    (tmp_path / "inbox" / "bmbp" / f"{'a' * 32}.json").write_bytes(non_user_batch(origin))
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        assert store.ingest_inbox(tmp_path / "inbox").batches_invalid == 1
        assert store.get_summary_counts()["events"] == 0
        (health,) = store.list_health()
        assert (health["total_invalid_batches"], health["rejected_non_user"]) == (1, 1)
        reasons = store.conn.execute("SELECT reason FROM invalid_batches").fetchall()
        assert [row["reason"] for row in reasons] == ["non_user_origin"]
        report = digest.render_digest_markdown(digest.build_evidence_payload(store))
    rows = [
        [cell.strip() for cell in line.split("|")]
        for line in report.splitlines()
        if "Non-User" in line or line.startswith("| `bmbp`")
    ]
    assert dict(zip(*rows, strict=True))["Non-User"] == "1"


def test_store_adds_the_rejected_non_user_column(tmp_path: Path) -> None:
    path = tmp_path / "db" / "s.sqlite3"
    with ImprovementStore(path) as store:
        store.conn.execute("ALTER TABLE ingestion_health DROP COLUMN rejected_non_user")
        store.conn.execute("INSERT INTO ingestion_health(host) VALUES('bmbp')")
        store.conn.commit()
    with ImprovementStore(path) as store:
        assert store.list_health()[0]["rejected_non_user"] == 0


# --- build stamp and prompt delivery (SI-1) -------------------------------------


def packaging(name: str) -> str:
    return (REPO / "packaging" / name).read_text(encoding="utf-8")


def test_build_scripts_stamp_the_source_revision_before_signing() -> None:
    dev_build = packaging("macos/dev_build.sh")
    for script in (dev_build, packaging("macos/build_app.sh")):
        assert re.search(r'^source .*dev_sign_lib\.sh"?$', script, re.MULTILINE)
        assert re.search(r"^stamp_source_revision ", script, re.MULTILINE)
    # build_app.sh leaves signing to sign_app.sh; dev_build.sh signs in place.
    assert not re.search(
        r"^\s*(codesign --force|sign_with_identity)", packaging("macos/build_app.sh"), re.M
    )
    signing = [
        m.start()
        for m in re.finditer(r"^\s*(codesign --force|sign_with_identity)", dev_build, re.M)
    ]
    assert signing and dev_build.index("\nstamp_source_revision ") < min(signing)
    install = packaging("macos/dev_install.sh")
    copied = install.index('"$build_app/Contents/Info.plist"')
    assert copied < install.index("sign_with_identity", copied)


def test_delivery_units_trigger_on_new_files() -> None:
    plist = plistlib.loads(
        packaging("improvement/launchd/com.deskagent.improvement.sender.plist").encode()
    )
    assert any(p.endswith("/DeskAgent/runs") for p in plist["WatchPaths"])
    assert (plist["ThrottleInterval"], plist["StartInterval"]) == (60, 300)

    def unit(kind: str) -> configparser.ConfigParser:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read_string(packaging(f"improvement/systemd/deskagent-improvement.{kind}"))
        return parser

    path = unit("path")["Path"]
    assert path["PathChanged"].endswith("/inbox/bmbp")
    assert path["Unit"] == "deskagent-improvement.service"
    assert path["TriggerLimitIntervalSec"] == "0"
    assert unit("service")["Unit"]["StartLimitIntervalSec"] == "0"
    assert unit("timer")["Timer"]["OnUnitActiveSec"] == "15min"


# --- SI-1 review fixes ----------------------------------------------------------


def test_full_outbox_sends_first_and_holds_cursor_across_files(tmp_path: Path) -> None:
    cfg = config(
        tmp_path,
        mode="ssh",
        ssh_alias="mini",
        max_outbox_batches=1,
        max_events_per_batch=1,
    )
    first_file = write(cfg, "a.jsonl", raw(run="r1"))
    os.utime(first_file, (1, 1))
    initial = run_sender_once(cfg, now_s=lambda: 100.0, ssh_transport=failing_transport)
    assert (initial.ok, initial.pending_outbox, initial.dropped_overflow) == (False, 1, 0)

    second_file = write(cfg, "b.jsonl", raw(run="r2") + raw("result", 2, run="r2"))
    os.utime(second_file, (2, 2))
    # During backoff, outbox is still full: hold cursor on b.jsonl, drop nothing, prune nothing.
    during_backoff = run_sender_once(cfg, now_s=lambda: 105.0, ssh_transport=failing_transport)
    assert (
        during_backoff.deferred_backoff,
        during_backoff.new_events,
        during_backoff.dropped_overflow,
        during_backoff.pruned_files,
        during_backoff.pending_outbox,
    ) == (True, 0, 0, 0, 1)

    # Once backoff clears, sender alternates flush and scan in turns until both finish.
    deliver = good_transport(tmp_path / "inbox")
    recovered = run_sender_once(cfg, now_s=lambda: 200.0, ssh_transport=deliver)
    assert (
        recovered.ok,
        recovered.sent_batches,
        recovered.pending_outbox,
        recovered.dropped_overflow,
    ) == (True, 3, 0, 0)
    assert [e["event"] for e in inbox_events(tmp_path / "inbox")] == [
        "run_start",
        "run_start",
        "result",
    ]


def test_empty_outbox_drops_single_batch_exceeding_outbox_bytes(tmp_path: Path) -> None:
    cfg = config(tmp_path, max_outbox_bytes=128, max_events_per_batch=1)
    write(cfg, "a.jsonl", raw())
    result = run_sender_once(cfg)
    assert (result.ok, result.pending_outbox, result.dropped_overflow) == (True, 0, 1)


def test_invalid_and_unreadable_outbox_batches_are_quarantined_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path, mode="ssh", ssh_alias="mini")
    outbox = cfg.state_dir / "outbox"
    outbox.mkdir(parents=True)
    (outbox / "000000000001-corrupt.json").write_bytes(b"{not json\n")
    (outbox / "000000000002-badschema.json").write_bytes(b'{"v":99}\n')
    target = tmp_path / "outside.json"
    target.write_text("secret", encoding="utf-8")
    (outbox / "000000000003-link.json").symlink_to(target)
    unreadable = outbox / "000000000004-unreadable.json"
    unreadable.write_bytes(b'{"v":1}\n')

    real_read_bytes = Path.read_bytes

    def fail_unreadable(self: Path) -> bytes:
        if self == unreadable:
            raise PermissionError(13, "denied")
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", fail_unreadable)
    write(cfg, "a.jsonl", raw())
    deliver = good_transport(tmp_path / "inbox")
    result = run_sender_once(cfg, now_s=lambda: 100.0, ssh_transport=deliver)

    assert (result.ok, result.deferred_backoff, result.pending_outbox) == (True, False, 0)
    assert result.sent_batches == 1
    assert result.quarantined_batches == 4
    assert sender.sender_status(cfg.state_dir)["quarantined_batches"] == 4
    assert sender.sender_status(cfg.state_dir)["retry"]["consecutive_failures"] == 0
    assert [e["origin"] for e in inbox_events(tmp_path / "inbox")] == ["user"]
    qdir = cfg.state_dir / "quarantine"
    assert stat.S_IMODE(qdir.stat().st_mode) == 0o700
    assert sorted(p.name for p in qdir.iterdir()) == [
        "000000000001-corrupt.json",
        "000000000002-badschema.json",
        "000000000004-unreadable.json",
    ]
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in qdir.iterdir())
    assert target.exists()  # symlink itself was removed without touching its target


def test_quarantine_is_bounded_and_unlinks_oversized_files(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    outbox = cfg.state_dir / "outbox"
    outbox.mkdir(parents=True)
    for idx in range(sender.MAX_QUARANTINE_FILES + 4):
        bad = outbox / f"{idx:012d}-bad.json"
        bad.write_bytes(b"{bad\n")
        os.utime(bad, (idx + 1, idx + 1))
    oversized = outbox / "999999999999-huge.json"
    oversized.write_bytes(b"x" * (sender.MAX_QUARANTINE_BYTES + 1))

    result = run_sender_once(cfg)
    assert result.ok
    assert result.quarantined_batches == sender.MAX_QUARANTINE_FILES + 5
    qfiles = sorted(p.name for p in (cfg.state_dir / "quarantine").iterdir())
    assert len(qfiles) == sender.MAX_QUARANTINE_FILES
    assert "999999999999-huge.json" not in qfiles


def test_rewritten_longer_file_resets_cursor_and_rechecks_origin(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    path = write(cfg, "a.jsonl", raw(run="r1"))
    inode = path.stat().st_ino
    first = run_sender_once(cfg)
    assert first.new_events == 1

    # Rewrite in place (same inode) to a LONGER test run.
    with path.open("w", encoding="utf-8") as handle:
        handle.write(
            raw(run="r2", origin="test")
            + raw("engine_ready", 2, run="r2")
            + raw("result", 3, run="r2")
        )
    assert path.stat().st_ino == inode
    second = run_sender_once(cfg)
    assert (second.new_events, second.gaps) == (0, 1)
    assert skipped(cfg, second) == NO_SKIPS | {"test": 1}
    assert len(inbox_events(tmp_path / "inbox")) == 1

    # Rewrite in place again (same inode, even longer) to a new user run.
    with path.open("w", encoding="utf-8") as handle:
        handle.write(
            raw(run="r3", origin="user")
            + raw("engine_ready", 2, run="r3")
            + raw("scene_ready", 3, run="r3")
            + raw("result", 4, run="r3")
        )
    assert path.stat().st_ino == inode
    third = run_sender_once(cfg)
    assert (third.new_events, third.gaps) == (4, 2)
    assert [e["event"] for e in inbox_events(tmp_path / "inbox")] == [
        "run_start",
        "run_start",
        "engine_ready",
        "scene_ready",
        "result",
    ]


def test_legacy_state_without_header_hash_rechecks_origin(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    path = write(cfg, "a.jsonl", raw(run="r1"))
    run_sender_once(cfg)
    state_path = cfg.state_dir / "tail_state.json"
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    for meta in saved["files"].values():
        meta.pop("header_hash", None)
        meta.pop("start_sent", None)
    state_path.write_text(json.dumps(saved), encoding="utf-8")

    # File rewritten in place to a longer test run before sender restarts.
    with path.open("w", encoding="utf-8") as handle:
        handle.write(raw(run="r2", origin="test") + raw("result", 2, run="r2"))
    result = run_sender_once(cfg)
    assert (result.new_events, result.gaps) == (0, 1)
    assert skipped(cfg, result) == NO_SKIPS | {"test": 1}


def test_backfill_skipped_user_file_sends_run_start_once_on_later_appends(tmp_path: Path) -> None:
    cfg = config(tmp_path, backfill_files=1)
    u = write(cfg, "user.jsonl", raw(run="ru", source_rev="aaaaaaa"))
    t = write(cfg, "test.jsonl", raw(run="rt", origin="test"))
    n = write(cfg, "new.jsonl", raw(run="rn"))
    os.utime(u, (1, 1))
    os.utime(t, (2, 2))
    os.utime(n, (3, 3))
    assert run_sender_once(cfg).new_events == 1

    write(cfg, "user.jsonl", raw("engine_ready", 2, run="ru"))
    write(cfg, "test.jsonl", raw("result", 2, run="rt"))
    second = run_sender_once(cfg)
    assert second.new_events == 2
    assert skipped(cfg, second) == NO_SKIPS | {"test": 1}

    write(cfg, "user.jsonl", raw("result", 3, run="ru"))
    third = run_sender_once(cfg)
    assert third.new_events == 1
    events = [e for e in inbox_events(tmp_path / "inbox") if e["source_rev"] == "aaaaaaa"]
    assert [(e["event"], e["origin"]) for e in events] == [
        ("run_start", "user"),
        ("engine_ready", "user"),
        ("result", "user"),
    ]


def test_runlog_test_session_reads_small_regular_file_safely() -> None:
    swift = (REPO / "mac" / "DeskAgent" / "RunLog.swift").read_text(encoding="utf-8")
    body = swift.split("static func activeTestSession(", 1)[1].split(
        "static func resolveOrigin(", 1
    )[0]
    assert "Data(contentsOf:" not in body
    for token in ("O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC", "S_IFREG", "maxTestSessionBytes"):
        assert token in body


def test_scans_before_sending_and_saves_run_deleted_during_upload(tmp_path: Path) -> None:
    cfg = config(
        tmp_path,
        mode="ssh",
        ssh_alias="mini",
        max_outbox_batches=2,
        max_events_per_batch=2,
    )
    first_file = write(cfg, "a.jsonl", raw(run="r1") + raw("result", 2, run="r1"))
    os.utime(first_file, (1, 1))
    initial = run_sender_once(cfg, now_s=lambda: 100.0, ssh_transport=failing_transport)
    assert (initial.ok, initial.pending_outbox) == (False, 1)

    second_file = write(cfg, "b.jsonl", raw(run="r2") + raw("result", 2, run="r2"))
    os.utime(second_file, (2, 2))
    deliver = good_transport(tmp_path / "inbox")
    deleted = False

    def deleting_transport(data: bytes, c: SenderConfig) -> dict[str, Any]:
        nonlocal deleted
        if not deleted:
            deleted = True
            second_file.unlink()
        ack: dict[str, Any] = deliver(data, c)
        return ack

    recovered = run_sender_once(cfg, now_s=lambda: 200.0, ssh_transport=deleting_transport)
    assert (
        recovered.ok,
        recovered.sent_batches,
        recovered.pending_outbox,
        recovered.gaps,
    ) == (True, 2, 0, 0)
    events = inbox_events(tmp_path / "inbox")
    assert len(events) == 4
    assert len({e["run"] for e in events}) == 2
    assert sorted(e["event"] for e in events) == ["result", "result", "run_start", "run_start"]


def test_alternates_scan_and_send_and_counts_mid_upload_disappearance_as_gap(
    tmp_path: Path,
) -> None:
    cfg = config(
        tmp_path,
        mode="ssh",
        ssh_alias="mini",
        max_outbox_batches=1,
        max_events_per_batch=1,
    )
    first_file = write(cfg, "a.jsonl", raw(run="r1") + raw("result", 2, run="r1"))
    os.utime(first_file, (1, 1))
    second_file = write(cfg, "b.jsonl", raw(run="r2") + raw("result", 2, run="r2"))
    os.utime(second_file, (2, 2))
    deliver = good_transport(tmp_path / "inbox")
    deleted = False

    def pruning_transport(data: bytes, c: SenderConfig) -> dict[str, Any]:
        nonlocal deleted
        if not deleted:
            deleted = True
            second_file.unlink()
        ack: dict[str, Any] = deliver(data, c)
        return ack

    result = run_sender_once(cfg, now_s=lambda: 100.0, ssh_transport=pruning_transport)
    assert (
        result.ok,
        result.sent_batches,
        result.pending_outbox,
        result.pruned_files,
        result.gaps,
    ) == (True, 2, 0, 1, 1)
    assert [e["event"] for e in inbox_events(tmp_path / "inbox")] == ["run_start", "result"]


def test_disappeared_unread_tail_after_result_counts_as_gap(tmp_path: Path) -> None:
    cfg = config(
        tmp_path,
        mode="ssh",
        ssh_alias="mini",
        max_outbox_batches=1,
        max_events_per_batch=1,
    )
    run_file = write(
        cfg,
        "a.jsonl",
        raw(run="r1") + raw("result", 2, run="r1") + raw("interrupt", 3, run="r1"),
    )
    deliver = good_transport(tmp_path / "inbox")
    calls = 0

    def delete_after_result(data: bytes, c: SenderConfig) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 2:
            run_file.unlink()
        ack: dict[str, Any] = deliver(data, c)
        return ack

    result = run_sender_once(cfg, now_s=lambda: 100.0, ssh_transport=delete_after_result)
    assert (
        result.ok,
        result.sent_batches,
        result.pending_outbox,
        result.pruned_files,
        result.gaps,
    ) == (True, 2, 0, 1, 1)
    assert [e["event"] for e in inbox_events(tmp_path / "inbox")] == ["run_start", "result"]


def test_quarantined_full_outbox_does_not_block_turn_loop(tmp_path: Path) -> None:
    cfg = config(
        tmp_path,
        mode="ssh",
        ssh_alias="mini",
        max_outbox_batches=1,
        max_events_per_batch=2,
    )
    outbox = cfg.state_dir / "outbox"
    outbox.mkdir(parents=True)
    (outbox / "000000000001-corrupt.json").write_bytes(b"{not json\n")
    write(cfg, "a.jsonl", raw(run="r1") + raw("result", 2, run="r1"))

    deliver = good_transport(tmp_path / "inbox")
    result = run_sender_once(cfg, now_s=lambda: 100.0, ssh_transport=deliver)
    assert (
        result.ok,
        result.quarantined_batches,
        result.sent_batches,
        result.pending_outbox,
        result.gaps,
    ) == (True, 1, 1, 0, 0)
    assert [e["event"] for e in inbox_events(tmp_path / "inbox")] == ["run_start", "result"]
