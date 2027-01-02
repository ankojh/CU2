"""Reporting accuracy: incremental buckets, stage timing, denominators and digest wording."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from deskagent.improvement import analyzer, digest, research, schema
from deskagent.improvement.receiver import receive_batch_bytes
from deskagent.improvement.store import ImprovementStore

NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)

Raw = dict[str, Any]


def ev(event: str, at: float, **extra: Any) -> Raw:
    return {"event": event, "at": at, **extra}


def waits(duration_ms: int, wake_source: str = "poll", *, warm: bool = True) -> list[Raw]:
    return [
        ev("run_start", 1, driver_warm=warm),
        ev("verify_wait", 2, duration_ms=duration_ms, wake_source=wake_source, ok=True),
    ]


def seed(
    store: ImprovementStore,
    inbox: Path,
    runs: dict[str, list[Raw]],
    *,
    host: str = "bmbp",
    source_rev: str = "aaaaaaa",
) -> list[tuple[str, str, int]]:
    """Ingest *runs* as one batch and return the affected run keys, without recomputing."""
    events: list[dict[str, Any]] = []
    for run_name, raws in runs.items():
        for payload in raws:
            seq = len(events) + 1
            events.append(
                schema.sanitize_raw_event(
                    {"run": run_name, **payload},
                    host_id=host,
                    id_salt=b"s" * 32,
                    source_rev=source_rev,
                    origin="user",
                    seq=seq,
                    file_hash=run_name,
                    line_offset=seq,
                    run_t0_s=float(raws[0]["at"]),
                    default_day="2027-01-01",
                    captured_at="2027-01-01T00:00:00Z",
                )
            )
    batch = {
        "v": 1,
        "format": schema.BATCH_FORMAT_V1,
        "batch_id": hashlib.sha256(json.dumps(events).encode()).hexdigest()[:32],
        "host": host,
        "source_rev": source_rev,
        "created_at": "2027-01-01T00:00:00Z",
        "events": events,
        "health": {},
    }
    receive_batch_bytes(json.dumps(batch).encode(), host=host, inbox_dir=inbox)
    return list(store.ingest_inbox(inbox).affected_runs)


def ingest(store: ImprovementStore, inbox: Path, runs: dict[str, list[Raw]], **kwargs: Any) -> None:
    analyzer.recompute_affected_runs(store, seed(store, inbox, runs, **kwargs))


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ImprovementStore]:
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as opened:
        yield opened


def test_new_run_does_not_reread_previous_run_events(
    store: ImprovementStore, tmp_path: Path
) -> None:
    ingest(store, tmp_path / "in", {"first": waits(400)})
    affected = seed(store, tmp_path / "in", {"second": waits(600)})
    ((_, new_run, _),) = affected

    statements: list[str] = []
    store.conn.set_trace_callback(statements.append)
    analyzer.recompute_affected_runs(store, affected)
    store.conn.set_trace_callback(None)

    event_reads = [
        s for s in statements if s.lstrip().upper().startswith("SELECT") and "FROM events" in s
    ]
    # The trace expands bound values, so every read must be scoped to the new run.
    assert event_reads and all(new_run in s for s in event_reads), event_reads
    rows = {
        r["stage"]: r
        for r in store.conn.execute("SELECT stage, count, sum_ms, max_ms FROM time_buckets")
    }
    assert (rows["verify_wait"]["count"], rows["verify_wait"]["sum_ms"]) == (2, 1000)
    assert rows["verify_wait"]["max_ms"] == 600
    assert rows["run_total"]["count"] == 2


def test_scene_ready_duration_is_capture_time(store: ImprovementStore, tmp_path: Path) -> None:
    ingest(
        store,
        tmp_path / "in",
        {"a": [ev("run_start", 1), ev("scene_ready", 5.0, started_at=4.7)]},
    )
    (row,) = store.conn.execute("SELECT sum_ms FROM time_buckets WHERE stage = 'scene_ready'")
    assert row["sum_ms"] == pytest.approx(300)


def test_denominator_is_the_comparable_stage_population(
    store: ImprovementStore, tmp_path: Path
) -> None:
    inbox = tmp_path / "in"
    ingest(
        store,
        inbox,
        {
            **{f"poll{n}": waits(900) for n in range(2)},
            **{f"ax{n}": waits(900, "ax_notification") for n in range(3)},
            **{f"cold{n}": waits(900, warm=False) for n in range(2)},
            # Same slice without this stage must not count.
            "no-wait": [ev("run_start", 1, driver_warm=True)],
        },
    )
    ingest(store, inbox, {f"other{n}": waits(900) for n in range(4)}, host="mini2")
    ingest(store, inbox, {f"rev{n}": waits(900) for n in range(6)}, source_rev="bbbbbbb")

    (issue,) = [
        i
        for i in analyzer.rank_issues(store, limit=100)
        if (i.stage, i.flow, i.host, i.source_rev, i.warm_class)
        == ("verify_wait", "poll", "bmbp", "aaaaaaa", "warm")
    ]
    assert (issue.count, issue.denominator) == (2, 5)


def test_failed_research_fetch_is_rate_limited_for_a_week(store: ImprovementStore) -> None:
    calls: list[str] = []

    def broken(query: str) -> list[dict[str, str]]:
        calls.append(query)
        raise OSError("offline")

    def lookup(after: timedelta) -> dict[str, Any]:
        return research.lookup_research(store, "cache drift", fetcher=broken, now_utc=NOW + after)

    lookup(timedelta())
    assert lookup(timedelta(days=7, seconds=-1))["rate_limited"]
    assert len(calls) == 1
    lookup(timedelta(days=7))
    assert len(calls) == 2


def test_digest_separates_failures_and_measured_excess(
    store: ImprovementStore, tmp_path: Path
) -> None:
    failed: list[Raw] = [
        ev("run_start", 1),
        ev("action_start", 2, id="s", tool="click"),
        ev("action_end", 3, id="s", tool="click", ok=False),
    ]
    ingest(store, tmp_path / "in", {"a": failed, "b": failed})
    md_path, json_path = digest.write_digest_artifacts(store, tmp_path / "out")

    (issue,) = [i for i in json.loads(json_path.read_text())["issues"] if i["stage"] == "action"]
    assert (issue["failure_count"], issue["retry_count"]) == (2, 0)
    # Two 1000 ms clicks against the 250 ms target; penalties are ranking weight only.
    assert issue["excess_delay_ms"] == 1500
    assert issue["estimated_time_lost_ms"] == 1500
    assert issue["priority_penalty_ms"] > 0

    section = next(
        part for part in md_path.read_text().split("\n### ") if "`action` / `click`" in part
    )
    assert "failures=2" in section and "retries=0" in section
    (lost,) = [line for line in section.splitlines() if "Estimated time lost" in line]
    assert "1500" in lost
    assert "penalty" in section.lower()


def test_metadata_and_generation_changes_preserve_one_run_clock(
    store: ImprovementStore, tmp_path: Path
) -> None:
    inbox = tmp_path / "in"
    ingest(
        store,
        inbox,
        {
            "mixed": [
                ev("run_start", 1, generation=28),
                ev("message", 1.1),
                ev("usage", 1.3),
                ev("action_start", 2, generation=28, tool="click", id="same"),
                ev("interrupt", 2.1, generation=28),
            ]
        },
    )
    ingest(
        store,
        inbox,
        {
            "mixed": [
                ev("action_end", 3, generation=29, tool="click", id="same", ok=True),
                ev("result", 4, generation=29, ok=True),
            ]
        },
    )
    (row,) = store.conn.execute("SELECT * FROM time_buckets WHERE stage = 'run_total'")
    assert (row["count"], row["sum_ms"]) == (1, 3000)
    assert not store.conn.execute("SELECT 1 FROM time_buckets WHERE stage='action'").fetchall()
    assert digest.build_evidence_payload(store)["outcomes"] == {"interrupted": 1}
    affected = seed(store, inbox, {"mixed": [ev("usage", 4.1), ev("usage", 4.2, generation=29)]})
    assert analyzer.recompute_affected_runs(store, affected) == 1


def test_completed_unverified_is_not_missing_and_untimed_planner_is_not_zero(
    store: ImprovementStore, tmp_path: Path
) -> None:
    ingest(
        store,
        tmp_path / "in",
        {
            "one": [
                ev("run_start", 1, generation=3),
                ev("usage", 1.1),
                ev("planner_attempt", 1.5, generation=3, cache_outcome="hit"),
                ev("planner_attempt", 2, generation=3, duration_ms=500),
                ev("result", 3, generation=3, ok=True),
            ]
        },
    )
    by_stage = {r["stage"]: r for r in store.conn.execute("SELECT * FROM time_buckets")}
    assert by_stage["run_total"]["incomplete_count"] == 0
    assert by_stage["planner_attempt"]["count"] == 1
    evidence = digest.build_evidence_payload(store)
    assert evidence["outcomes"] == {"unknown": 1}
    assert evidence["cache"]["hits"] == 1
