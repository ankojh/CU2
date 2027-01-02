"""Offline analysis, digest, research and retention tests for the CU2 improvement loop."""

from __future__ import annotations

import hashlib
import io
import json
import stat
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from deskagent.improvement import analyzer, digest, research, schema
from deskagent.improvement.receiver import receive_batch_bytes
from deskagent.improvement.store import ImprovementStore

NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)
DAY = "2027-01-01"

Raw = dict[str, Any]


def ev(event: str, at: float, **extra: Any) -> Raw:
    return {"event": event, "at": at, **extra}


def action(step: str, start: float, end: float, tool: str = "click", **end_extra: Any) -> list[Raw]:
    return [
        ev("action_start", start, id=step, tool=tool),
        ev("action_end", end, id=step, tool=tool, **end_extra),
    ]


def seed(
    store: ImprovementStore,
    inbox: Path,
    runs: dict[str, list[Raw]],
    *,
    host: str = "bmbp",
    source_rev: str = "unknown",
) -> None:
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
                    default_day=DAY,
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
    result = store.ingest_inbox(inbox)
    analyzer.recompute_affected_runs(store, result.affected_runs)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ImprovementStore]:
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as opened:
        yield opened


def summaries(store: ImprovementStore) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in store.conn.execute("SELECT * FROM run_summaries ORDER BY host, source_rev, run_id")
    ]


def test_union_spans_and_percentiles() -> None:
    assert analyzer.union_spans([]) == 0
    assert analyzer.union_spans([(0, 10), (5, 15), (20, 25), (21, 22), (9, 3)]) == 20
    assert analyzer.union_spans([(0, float("inf")), (1, 2)]) == 1
    values = [float(x) for x in range(100, 0, -1)]
    assert analyzer.compute_percentile(values, 50) == 50
    assert analyzer.compute_percentile(values, 95) == 95
    assert analyzer.compute_percentile([7.0], 95) == 7
    assert analyzer.compute_percentile([], 50) == 0


def test_run_summary_merges_spans_and_separates_human_wait(
    store: ImprovementStore, tmp_path: Path
) -> None:
    seed(
        store,
        tmp_path / "in",
        {
            "a": [
                ev("run_start", 10, driver_warm=True),
                *action("1", 11.0, 13.0),
                *action("2", 12.0, 14.0),
                ev("task_control", 14.0, code="card_shown"),
                ev("task_control", 17.0, code="card_answered"),
                ev("change_verified", 18.0),
                ev("change_verified", 19.0),
                ev("result", 20.0, ok=True),
            ]
        },
    )
    (row,) = summaries(store)
    assert row["duration_ms"] == 10_000
    assert row["action_time_ms"] == 3000
    assert row["human_wait_ms"] == 3000
    assert row["model_time_ms"] == 4000
    assert row["first_verified_ms"] == 8000
    assert (row["outcome"], row["warm_class"]) == ("verified", "warm")


def test_actions_pair_only_within_run_generation_step_and_tool(
    store: ImprovementStore, tmp_path: Path
) -> None:
    seed(
        store,
        tmp_path / "in",
        {
            "a": [
                ev("run_start", 1),
                ev("action_start", 2, id="cross-gen", tool="click", generation=0),
                ev("action_end", 3, id="cross-gen", tool="click", generation=1),
                ev("action_start", 2, id="other-tool", tool="click"),
                ev("action_end", 3, id="other-tool", tool="type_text"),
                ev("action_start", 2, id="cross-run", tool="click"),
                *action("dup", 2, 3),
                ev("action_start", 2.5, id="dup", tool="click"),
                ev("result", 4, ok=True),
            ],
            "b": [ev("run_start", 1), ev("action_end", 3, id="cross-run", tool="click")],
        },
    )
    assert all(row["action_time_ms"] == 0 for row in summaries(store))
    stages = {r["stage"] for r in store.conn.execute("SELECT stage FROM time_buckets")}
    assert "action" not in stages


def test_unverified_interrupted_and_owner_veto_are_not_successes(
    store: ImprovementStore, tmp_path: Path
) -> None:
    seed(
        store,
        tmp_path / "in",
        {
            "claimed": [ev("run_start", 1), ev("result", 2, ok=True, outcome="ok")],
            "interrupted": [ev("run_start", 1), ev("change_verified", 2), ev("interrupt", 3)],
            "vetoed": [ev("run_start", 1), ev("input", 1.5), ev("change_verified", 2)],
        },
    )
    rows = summaries(store)
    assert sorted(r["outcome"] for r in rows) == ["interrupted", "unknown", "unknown"]
    assert all(r["first_verified_ms"] is None and r["ok"] == 0 for r in rows)


def test_warm_cold_revision_and_host_stay_separate(store: ImprovementStore, tmp_path: Path) -> None:
    inbox = tmp_path / "in"
    slow = ev("verify_wait", 2, duration_ms=900, ok=True)
    for host, rev, warm in (
        ("bmbp", "aaaaaaa", True),
        ("bmbp", "bbbbbbb", False),
        ("mini2", "aaaaaaa", True),
    ):
        seed(
            store,
            inbox,
            {f"{rev}{warm}{n}": [ev("run_start", 1, driver_warm=warm), slow] for n in range(2)},
            host=host,
            source_rev=rev,
        )
    keys = {
        (i.host, i.source_rev, i.warm_class, i.count)
        for i in analyzer.rank_issues(store, limit=100)
        if i.stage == "verify_wait"
    }
    assert keys == {
        ("bmbp", "aaaaaaa", "warm", 2),
        ("bmbp", "bbbbbbb", "cold", 2),
        ("mini2", "aaaaaaa", "warm", 2),
    }


def test_patterns_need_three_distinct_verified_runs(
    store: ImprovementStore, tmp_path: Path
) -> None:
    def flow(*, verified: bool = True) -> list[Raw]:
        once = [*action("1", 2, 3), *action("2", 3, 4, "type_text")]
        tail = [ev("change_verified", 5)] if verified else []
        return [ev("run_start", 1), *once, *tail]

    repeated = [
        ev("run_start", 1),
        *[e for i in range(5) for e in action(str(i), 2 + i, 2.5 + i, "scroll")],
        ev("change_verified", 9),
    ]
    inbox = tmp_path / "in"
    seed(store, inbox, {"a": flow(), "b": flow(), "r": repeated, "u": flow(verified=False)})
    assert analyzer.detect_recurring_patterns(store) == []
    seed(store, inbox, {"c": flow()})
    (pattern,) = analyzer.detect_recurring_patterns(store)
    assert pattern["tool_sequence"] == ["click", "type_text"]
    assert pattern["distinct_run_count"] == 3
    assert "do not imply identical intent" in pattern["note"]


def test_anonymized_bmbp_sample(store: ImprovementStore, tmp_path: Path) -> None:
    calls = [
        *[("launch_app", 3.949, True)] * 2,
        *[("get_window_state", 0.199, True)] * 7,
        *[("list_windows", 0.022, True)] * 5,
        ("bring_to_front", 0.1, False),
        ("bring_to_front", 0.1, False),
        ("bring_to_front", 0.1, True),
    ]
    raws = [ev("run_start", 1)]
    at = 2.0
    for index, (tool, seconds, ok) in enumerate(calls):
        raws += action(str(index), at, at + seconds, tool, ok=ok)
        at += seconds + 0.01
    raws.append(ev("result", at, ok=True))
    seed(store, tmp_path / "in", {"sample": raws})

    families = {
        (r["tool"], r["tool_family"])
        for r in store.conn.execute("SELECT tool, tool_family FROM events WHERE tool IS NOT NULL")
    }
    assert families == {
        ("launch_app", "setup"),
        ("bring_to_front", "setup"),
        ("get_window_state", "read_only"),
        ("list_windows", "read_only"),
    }
    (row,) = summaries(store)
    assert (row["retries"], row["verified"], row["ok"], row["outcome"]) == (0, 0, 0, "unknown")
    assert row["first_verified_ms"] is None and row["error_code"] is None
    buckets = {
        r["flow"]: r
        for r in store.conn.execute("SELECT * FROM time_buckets WHERE stage = 'action'")
    }
    assert buckets["bring_to_front"]["retry_count"] == 0
    assert buckets["bring_to_front"]["failure_count"] == 2
    for tool, count, mean in (
        ("launch_app", 2, 3949),
        ("get_window_state", 7, 199),
        ("list_windows", 5, 22),
    ):
        assert buckets[tool]["count"] == count
        assert buckets[tool]["sum_ms"] / count == pytest.approx(mean, abs=0.01)
    assert analyzer.detect_recurring_patterns(store) == []
    assert store.list_patterns() == []


def many_issues(store: ImprovementStore, inbox: Path, rev: str, wait_ms: int) -> None:
    runs: dict[str, list[Raw]] = {}
    for n in range(4):
        runs[f"{rev}-{n}"] = [
            ev("run_start", 1),
            ev("verify_wait", 2, duration_ms=wait_ms, ok=True),
            ev("grounding", 2, duration_ms=800),
            ev("visual_crop", 2, duration_ms=700),
            ev("hook_wait", 2, duration=0.6),
            ev("planner_attempt", 2, duration_ms=3000),
            ev("cache_event", 2, tool="profile_lookup", cache_outcome="miss", duration_ms=90),
            *action("s", 2, 4),
        ]
    seed(store, inbox, runs, source_rev=rev)


def test_rank_issues_caps_thresholds_and_baseline(store: ImprovementStore, tmp_path: Path) -> None:
    many_issues(store, tmp_path / "in", "aaaaaaa", 500)
    many_issues(store, tmp_path / "in", "bbbbbbb", 900)
    issues = analyzer.rank_issues(store, baseline_rev="aaaaaaa")
    assert len(issues) == 5
    lost = [i.estimated_time_lost_ms + i.priority_penalty_ms for i in issues]
    assert lost == sorted(lost, reverse=True)
    assert analyzer.rank_issues(store, min_samples=5) == []

    all_issues = analyzer.rank_issues(store, limit=100, baseline_rev="aaaaaaa")
    (wait,) = [i for i in all_issues if i.stage == "verify_wait" and i.source_rev == "bbbbbbb"]
    assert (wait.baseline_p50_ms, wait.delta_ms) == (500, 400)
    assert wait.confidence == "low"
    assert wait.code_location == "mac/DeskAgent/FastPathVerify.swift"
    assert wait.recommended_experiment
    assert wait.last_attempt is None

    store.conn.execute(
        "INSERT INTO candidates(dedupe_key, finding_id, state, base_sha, created_at, updated_at)"
        " VALUES('k', ?, 'rejected', 'abc', 'now', 'now')",
        (wait.finding_id,),
    )
    ranked = analyzer.rank_issues(store, limit=100)
    (again,) = [i for i in ranked if i.stage == "verify_wait" and i.source_rev == "bbbbbbb"]
    assert again.last_attempt is not None and again.last_attempt["state"] == "rejected"


def test_digest_is_capped_complete_and_private(store: ImprovementStore, tmp_path: Path) -> None:
    many_issues(store, tmp_path / "in", "aaaaaaa", 900)
    for key, state, kind in (("k1", "tested", "branch_test"), ("k2", "released", "deployed")):
        store.conn.execute(
            "INSERT INTO candidates(dedupe_key, finding_id, state, base_sha, evidence_kind,"
            " created_at, updated_at) VALUES(?, 'fnd_x', ?, 'abc', ?, 'now', 'now')",
            (key, state, kind),
        )
    md_path, json_path = digest.write_digest_artifacts(store, tmp_path / "out")
    evidence = json.loads(json_path.read_text())
    assert len(evidence["issues"]) == 5
    assert all(len(i["samples_ms"]) <= 3 for i in evidence["issues"])
    assert evidence["cache"]["misses"] == 4
    assert evidence["patterns"] == []
    assert evidence["ingestion_health"][0]["host"] == "bmbp"
    assert evidence["last_successful_sync"]
    assert {c["evidence_kind"] for c in evidence["candidates"]} == {"branch_test", "deployed"}
    markdown = md_path.read_text()
    assert markdown.count("\n### ") == 5
    assert "`branch_test`" in markdown and "`deployed`" in markdown
    assert stat.S_IMODE(json_path.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "leak",
    ["https://x.example/y", "sk-SYNTHETIC1234", "ghp_SYNTHETIC1234", "-----BEGIN KEY-----"],
)
def test_digest_privacy_sweep_rejects_leaks(
    store: ImprovementStore, tmp_path: Path, leak: str
) -> None:
    store.set_flag("disabled_features", [leak])
    with pytest.raises(ValueError, match="sensitive"):
        digest.write_digest_artifacts(store, tmp_path / "out")
    assert not (tmp_path / "out" / "digest.md").exists()


@pytest.mark.parametrize("leak", ["alice@example.com", "/home/alice/notes.txt"])
def test_digest_privacy_sweep_rejects_emails_and_paths(store: ImprovementStore, leak: str) -> None:
    store.set_flag("disabled_features", [leak])
    with pytest.raises(ValueError):
        digest.build_evidence_payload(store)


def test_research_terms_offline_and_weekly_limit(store: ImprovementStore) -> None:
    terms = research.sanitize_generic_terms("Click latency 12345 sk-abcdef r_abc123 http x")
    assert terms == "click latency"
    assert research.seed_baseline_research(store) == len(research.SEEDED_RESEARCH)
    assert research.seed_baseline_research(store) == 0

    offline = research.lookup_research(store, "cache drift", now_utc=NOW)
    assert offline["offline"] and offline["sources"] == []

    calls: list[str] = []

    def fetch(query: str) -> list[dict[str, str]]:
        calls.append(query)
        return [
            {"title": "t", "url": "https://example.org/a", "date": "2027", "note": "n"},
            {"title": "bad", "url": "file:///etc/passwd"},
        ]

    def lookup(after: timedelta) -> dict[str, Any]:
        return research.lookup_research(store, "cache drift", fetcher=fetch, now_utc=NOW + after)

    first = lookup(timedelta())
    assert [s["url"] for s in first["sources"]] == ["https://example.org/a"]
    assert (first["evidence_only"], first["trusted"]) == (True, False)
    limited = lookup(timedelta(seconds=7 * 86400 - 1))
    assert limited["rate_limited"] and (limited["evidence_only"], limited["trusted"]) == (
        True,
        False,
    )
    assert len(calls) == 1
    lookup(timedelta(seconds=7 * 86400))
    assert calls == ["cache drift", "cache drift"]

    def broken(query: str) -> list[dict[str, str]]:
        raise OSError("offline")

    stale = research.lookup_research(
        store, "cache drift", fetcher=broken, now_utc=NOW + timedelta(days=30)
    )
    assert stale["offline"] and stale["cached"] and stale["sources"]


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self


def test_arxiv_fetch_parses_and_forces_https(monkeypatch: pytest.MonkeyPatch) -> None:
    def entry(link: str) -> str:
        return (
            f"<entry><id>{link}</id><title> A\n  title </title>"
            f"<published>2027-01-02T03:04:05Z</published><summary>{'s' * 500}</summary></entry>"
        )

    feed = (
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        + entry("http://arxiv.org/abs/1")
        + entry("ftp://arxiv.org/abs/2")
        + entry("https://arxiv.org/abs/3")
        + "</feed>"
    )
    seen: list[tuple[str, float]] = []

    def urlopen(request: urllib.request.Request, timeout: float) -> FakeResponse:
        seen.append((request.full_url, timeout))
        return FakeResponse(feed.encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    results = research.fetch_arxiv_research("latency r_abc123 99", timeout_s=2, max_results=50)
    assert [r["url"] for r in results] == ["https://arxiv.org/abs/1", "https://arxiv.org/abs/3"]
    assert (results[0]["title"], results[0]["date"]) == ("A title", "2027-01-02")
    assert len(results[0]["note"]) == 240
    ((url, timeout),) = seen
    assert url.startswith("https://export.arxiv.org/api/query?search_query=all:latency&")
    assert url.endswith("max_results=5") and timeout == 2


def test_research_terms_drop_paths_and_emails() -> None:
    terms = research.sanitize_generic_terms("/Users/alice/payroll bob@acme.com")
    assert not {"alice", "bob", "acme"} & set(terms.split())


def test_retention_and_idempotent_second_cycle(store: ImprovementStore, tmp_path: Path) -> None:
    inbox = tmp_path / "in"
    seed(store, inbox, {"a": [ev("run_start", 1), ev("verify_wait", 2, duration_ms=9)]})
    digest.write_digest_artifacts(store, tmp_path / "out")
    again = store.ingest_inbox(inbox)
    assert (again.batches_processed, again.events_inserted) == (0, 0)
    assert analyzer.recompute_affected_runs(store, again.affected_runs) == 0

    kept = store.prune_retention(now_utc=datetime(2027, 1, 30, tzinfo=UTC))
    assert (kept.deleted_events, kept.deleted_buckets) == (0, 0)
    events_gone = store.prune_retention(now_utc=datetime(2027, 2, 15, tzinfo=UTC))
    assert events_gone.deleted_events == 2 and events_gone.deleted_buckets == 0
    assert store.prune_retention(now_utc=datetime(2027, 5, 1, tzinfo=UTC)).deleted_buckets > 0


def test_run_summaries_follow_aggregate_retention(store: ImprovementStore, tmp_path: Path) -> None:
    seed(store, tmp_path / "in", {"a": [ev("run_start", 1)]})
    store.prune_retention(now_utc=datetime(2028, 1, 1, tzinfo=UTC))
    assert summaries(store) == []
