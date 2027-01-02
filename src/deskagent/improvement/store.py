"""Private owner-only SQLite store for the CU2 mini improvement loop.

Stores sanitized v1 telemetry events, processed batch receipts, incrementally
updated run summaries, compact indexed time buckets, recurring tool patterns,
weekly-rate-limited generic research cache entries, candidate branch state and
persistent disable/rollback switches.

Retention defaults:
- Raw sanitized events: 30 days (pruned only after durable commit).
- Compact aggregates (time buckets): 90 days.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .schema import (
    DEFAULT_AGGREGATE_RETENTION_DAYS,
    DEFAULT_EVENT_RETENTION_DAYS,
    FILE_MODE,
    MAX_BATCH_BYTES,
    MAX_EVENTS_PER_BATCH,
    SchemaValidationError,
    ensure_private_dir,
    parse_strict_json_bytes,
    reject_symlink,
    utc_now_iso,
    validate_host_id,
    validate_v1_batch,
)

__all__ = [
    "DB_SCHEMA_VERSION",
    "ImprovementStore",
    "IngestResult",
    "PruneResult",
]

DB_SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS processed_batches (
    batch_id TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    batch_sha256 TEXT NOT NULL,
    source_created_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    processed_at TEXT NOT NULL,
    event_count INTEGER NOT NULL,
    inserted_count INTEGER NOT NULL,
    duplicate_count INTEGER NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invalid_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    host TEXT NOT NULL,
    batch_name TEXT NOT NULL,
    reason TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    event_key TEXT PRIMARY KEY,
    host TEXT NOT NULL,
    source_rev TEXT NOT NULL,
    run_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    worker_id TEXT,
    step_id TEXT,
    seq INTEGER NOT NULL,
    t_rel_ms REAL,
    mono_ms REAL NOT NULL,
    event TEXT NOT NULL,
    event_bucket TEXT NOT NULL,
    tool_family TEXT,
    tool TEXT,
    outcome TEXT,
    reason TEXT,
    code TEXT,
    error_code TEXT,
    error_kind TEXT,
    decision TEXT,
    join_outcome TEXT,
    route TEXT,
    cost_basis TEXT,
    cache_outcome TEXT,
    wake_source TEXT,
    coverage_tier TEXT,
    resource TEXT,
    source TEXT,
    input_kind TEXT,
    path_kind TEXT,
    provider TEXT,
    state TEXT,
    refusal_limit TEXT,
    clock TEXT,
    model_class TEXT,
    metrics_json TEXT NOT NULL,
    flags_json TEXT NOT NULL,
    source_ts TEXT NOT NULL,
    received_ts TEXT NOT NULL,
    day_bucket TEXT NOT NULL,
    batch_id TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_run_gen
    ON events(host, run_id, generation, mono_ms);
CREATE INDEX IF NOT EXISTS idx_events_day
    ON events(day_bucket);
CREATE INDEX IF NOT EXISTS idx_events_source_ts
    ON events(source_ts);

CREATE TABLE IF NOT EXISTS run_summaries (
    host TEXT NOT NULL,
    run_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    source_rev TEXT NOT NULL,
    day_bucket TEXT NOT NULL,
    input_kind TEXT NOT NULL,
    path_kind TEXT NOT NULL,
    warm_class TEXT NOT NULL,
    model_class TEXT NOT NULL,
    outcome TEXT NOT NULL,
    ok INTEGER NOT NULL,
    verified INTEGER NOT NULL,
    interrupted INTEGER NOT NULL,
    stopped INTEGER NOT NULL,
    timed_out INTEGER NOT NULL,
    duration_ms REAL NOT NULL,
    action_time_ms REAL NOT NULL,
    model_time_ms REAL NOT NULL,
    verify_wait_ms REAL NOT NULL,
    hook_wait_ms REAL NOT NULL,
    human_wait_ms REAL NOT NULL,
    first_verified_ms REAL,
    retries INTEGER NOT NULL,
    error_code TEXT,
    tool_sequence_json TEXT NOT NULL,
    cache_hits INTEGER NOT NULL,
    cache_misses INTEGER NOT NULL,
    cache_invalidations INTEGER NOT NULL,
    work_avoided INTEGER NOT NULL,
    event_count INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (host, run_id, generation)
);

CREATE INDEX IF NOT EXISTS idx_run_summaries_day
    ON run_summaries(day_bucket, host, source_rev, warm_class);

CREATE TABLE IF NOT EXISTS run_observations (
    host TEXT NOT NULL,
    run_id TEXT NOT NULL,
    generation INTEGER NOT NULL,
    stages_json TEXT NOT NULL,
    PRIMARY KEY (host, run_id, generation),
    FOREIGN KEY (host, run_id, generation)
        REFERENCES run_summaries(host, run_id, generation) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS time_buckets (
    day_bucket TEXT NOT NULL,
    host TEXT NOT NULL,
    source_rev TEXT NOT NULL,
    warm_class TEXT NOT NULL,
    stage TEXT NOT NULL,
    flow TEXT NOT NULL,
    count INTEGER NOT NULL,
    sum_ms REAL NOT NULL,
    max_ms REAL NOT NULL,
    timeout_count INTEGER NOT NULL,
    incomplete_count INTEGER NOT NULL,
    retry_count INTEGER NOT NULL,
    failure_count INTEGER NOT NULL DEFAULT 0,
    error_counts_json TEXT NOT NULL,
    samples_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (day_bucket, host, source_rev, warm_class, stage, flow)
);

CREATE INDEX IF NOT EXISTS idx_time_buckets_stage
    ON time_buckets(stage, flow, day_bucket);

CREATE TABLE IF NOT EXISTS ingestion_health (
    host TEXT PRIMARY KEY,
    last_sync_at TEXT,
    last_batch_id TEXT,
    total_batches INTEGER NOT NULL DEFAULT 0,
    total_events INTEGER NOT NULL DEFAULT 0,
    total_duplicates INTEGER NOT NULL DEFAULT 0,
    total_invalid_batches INTEGER NOT NULL DEFAULT 0,
    gaps INTEGER NOT NULL DEFAULT 0,
    malformed INTEGER NOT NULL DEFAULT 0,
    dropped_overflow INTEGER NOT NULL DEFAULT 0,
    unknown_events INTEGER NOT NULL DEFAULT 0,
    pruned_files INTEGER NOT NULL DEFAULT 0,
    replaced_files INTEGER NOT NULL DEFAULT 0,
    backfill_truncated INTEGER NOT NULL DEFAULT 0,
    rejected_non_user INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS patterns (
    pattern_id TEXT PRIMARY KEY,
    tool_sequence_json TEXT NOT NULL,
    distinct_run_count INTEGER NOT NULL,
    sample_runs_json TEXT NOT NULL,
    verified_only INTEGER NOT NULL,
    recommend_reuse INTEGER NOT NULL,
    note TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS research_cache (
    topic_key TEXT PRIMARY KEY,
    generic_terms TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    evidence_only INTEGER NOT NULL DEFAULT 1,
    offline INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT UNIQUE NOT NULL,
    finding_id TEXT NOT NULL,
    state TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    candidate_sha TEXT,
    branch_name TEXT,
    metric_name TEXT,
    baseline_value REAL,
    candidate_value REAL,
    delta_pct REAL,
    sample_count INTEGER NOT NULL DEFAULT 0,
    changed_files_json TEXT NOT NULL DEFAULT '[]',
    revert_cmd TEXT,
    evidence_kind TEXT NOT NULL DEFAULT 'branch_test',
    baseline_host TEXT,
    baseline_stage TEXT,
    baseline_flow TEXT,
    baseline_warm_class TEXT,
    baseline_live_p50_ms REAL,
    release_rev TEXT,
    released_at TEXT,
    cooldown_until TEXT,
    notes TEXT,
    feature_flag TEXT,
    kind TEXT NOT NULL DEFAULT 'change',
    revert_of_id INTEGER,
    merged_sha TEXT,
    pushed_at TEXT,
    merged_at TEXT,
    ci_status TEXT,
    hold_reason TEXT,
    rebase_count INTEGER NOT NULL DEFAULT 0,
    allowed_prefixes_json TEXT,
    max_files INTEGER,
    max_diff_lines INTEGER,
    requested_code INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS control_flags (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class IngestResult:
    batches_seen: int
    batches_processed: int
    batches_duplicate: int
    batches_invalid: int
    events_inserted: int
    events_duplicate: int
    events_excluded_self: int
    affected_runs: tuple[tuple[str, str, int], ...]
    pruned_batch_files: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "batches_seen": self.batches_seen,
            "batches_processed": self.batches_processed,
            "batches_duplicate": self.batches_duplicate,
            "batches_invalid": self.batches_invalid,
            "events_inserted": self.events_inserted,
            "events_duplicate": self.events_duplicate,
            "events_excluded_self": self.events_excluded_self,
            "affected_runs": len(self.affected_runs),
            "pruned_batch_files": self.pruned_batch_files,
        }


@dataclass(frozen=True)
class PruneResult:
    deleted_events: int
    deleted_buckets: int

    def to_dict(self) -> dict[str, int]:
        return {
            "deleted_events": self.deleted_events,
            "deleted_buckets": self.deleted_buckets,
        }


class ImprovementStore:
    """Owner-only SQLite store for telemetry ingestion, analysis and loop state."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        ensure_private_dir(db_path.parent)
        reject_symlink(db_path)
        self._conn = sqlite3.connect(
            str(db_path),
            timeout=5.0,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA secure_delete=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._secure_files()
        self._conn.executescript(_SCHEMA_SQL)
        with self.transaction() as conn:
            if "failure_count" not in {
                r["name"] for r in conn.execute("PRAGMA table_info(time_buckets)")
            }:
                conn.execute(
                    "ALTER TABLE time_buckets ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0"
                )
        self._migrate_schema()
        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('version', ?)",
            (str(DB_SCHEMA_VERSION),),
        )
        self._secure_files()

    def _migrate_schema(self) -> None:
        """Apply additive migrations for existing SQLite databases."""
        cols = {
            str(r["name"]) for r in self._conn.execute("PRAGMA table_info(candidates)").fetchall()
        }
        additions = (
            ("baseline_host", "TEXT"),
            ("baseline_stage", "TEXT"),
            ("baseline_flow", "TEXT"),
            ("baseline_warm_class", "TEXT"),
            ("baseline_live_p50_ms", "REAL"),
            ("feature_flag", "TEXT"),
            ("kind", "TEXT NOT NULL DEFAULT 'change'"),
            ("revert_of_id", "INTEGER"),
            ("merged_sha", "TEXT"),
            ("pushed_at", "TEXT"),
            ("merged_at", "TEXT"),
            ("ci_status", "TEXT"),
            ("hold_reason", "TEXT"),
            ("rebase_count", "INTEGER NOT NULL DEFAULT 0"),
            ("allowed_prefixes_json", "TEXT"),
            ("max_files", "INTEGER"),
            ("max_diff_lines", "INTEGER"),
            ("requested_code", "INTEGER NOT NULL DEFAULT 0"),
        )
        for col_name, col_type in additions:
            if col_name not in cols:
                self._conn.execute(f"ALTER TABLE candidates ADD COLUMN {col_name} {col_type}")
        health_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(ingestion_health)").fetchall()
        }
        if "rejected_non_user" not in health_cols:
            self._conn.execute(
                "ALTER TABLE ingestion_health ADD COLUMN rejected_non_user INTEGER NOT NULL DEFAULT 0"
            )

    def _secure_files(self) -> None:
        for suffix in ("", "-wal", "-shm", "-journal"):
            candidate = Path(f"{self.db_path}{suffix}")
            if candidate.exists():
                with contextlib.suppress(OSError):
                    os.chmod(candidate, FILE_MODE)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ImprovementStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except Exception:
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")
            raise

    def ingest_inbox(
        self,
        inbox_dir: Path,
        *,
        prune_processed: bool = True,
        received_at: str | None = None,
    ) -> IngestResult:
        """Transactionally drain new validated batches from *inbox_dir* into SQLite."""
        now_iso = received_at or utc_now_iso()
        batches_seen = 0
        batches_processed = 0
        batches_duplicate = 0
        batches_invalid = 0
        events_inserted = 0
        events_duplicate = 0
        events_excluded_self = 0
        pruned_files = 0
        affected: set[tuple[str, str, int]] = set()

        if not inbox_dir.exists() or not inbox_dir.is_dir():
            return IngestResult(0, 0, 0, 0, 0, 0, 0, (), 0)

        host_dirs = sorted(
            p for p in inbox_dir.iterdir() if p.is_dir() and not p.name.startswith(".")
        )
        for host_dir in host_dirs:
            try:
                host = validate_host_id(host_dir.name)
            except SchemaValidationError:
                continue
            batch_files = sorted(
                p for p in host_dir.iterdir() if p.is_file() and p.name.endswith(".json")
            )
            for batch_path in batch_files:
                batches_seen += 1
                try:
                    reject_symlink(batch_path)
                    raw = batch_path.read_bytes()
                    digest = hashlib.sha256(raw).hexdigest()
                    parsed = parse_strict_json_bytes(raw, max_bytes=MAX_BATCH_BYTES)
                    batch = validate_v1_batch(
                        parsed,
                        expected_host=host,
                        max_events=MAX_EVENTS_PER_BATCH,
                    )
                except (OSError, SchemaValidationError) as exc:
                    batches_invalid += 1
                    with self.transaction() as conn:
                        conn.execute(
                            "INSERT INTO invalid_batches(host, batch_name, reason, recorded_at) VALUES(?,?,?,?)",
                            (host, batch_path.name[:80], str(exc)[:160], now_iso),
                        )
                        conn.execute(
                            """
                            INSERT INTO ingestion_health(host, total_invalid_batches)
                            VALUES(?, 1)
                            ON CONFLICT(host) DO UPDATE SET
                                total_invalid_batches = total_invalid_batches + 1
                            """,
                            (host,),
                        )
                    if prune_processed:
                        quarantine = ensure_private_dir(inbox_dir / ".quarantine" / host)
                        with contextlib.suppress(OSError):
                            os.replace(batch_path, quarantine / batch_path.name)
                    continue

                non_user_count = sum(1 for item in batch["events"] if item.get("origin") != "user")
                if non_user_count:
                    batches_invalid += 1
                    with self.transaction() as conn:
                        conn.execute(
                            "INSERT INTO invalid_batches(host, batch_name, reason, recorded_at) VALUES(?,?,?,?)",
                            (host, batch_path.name[:80], "non_user_origin", now_iso),
                        )
                        conn.execute(
                            """
                            INSERT INTO ingestion_health(host, total_invalid_batches, rejected_non_user)
                            VALUES(?, 1, ?)
                            ON CONFLICT(host) DO UPDATE SET
                                total_invalid_batches = total_invalid_batches + 1,
                                rejected_non_user = rejected_non_user + excluded.rejected_non_user
                            """,
                            (host, non_user_count),
                        )
                    if prune_processed:
                        quarantine = ensure_private_dir(inbox_dir / ".quarantine" / host)
                        with contextlib.suppress(OSError):
                            os.replace(batch_path, quarantine / batch_path.name)
                    continue

                batch_id = str(batch["batch_id"])
                health = batch["health"]
                with self.transaction() as conn:
                    existing = conn.execute(
                        "SELECT batch_sha256 FROM processed_batches WHERE batch_id = ?",
                        (batch_id,),
                    ).fetchone()
                    if existing is not None:
                        if str(existing["batch_sha256"]) == digest:
                            batches_duplicate += 1
                            conn.execute(
                                """
                                INSERT INTO ingestion_health(host, last_sync_at, total_duplicates)
                                VALUES(?, ?, 1)
                                ON CONFLICT(host) DO UPDATE SET
                                    last_sync_at = excluded.last_sync_at,
                                    total_duplicates = total_duplicates + 1
                                """,
                                (host, now_iso),
                            )
                            if prune_processed:
                                with contextlib.suppress(OSError):
                                    batch_path.unlink()
                                    pruned_files += 1
                        else:
                            batches_invalid += 1
                            conn.execute(
                                "INSERT INTO invalid_batches(host, batch_name, reason, recorded_at) VALUES(?,?,?,?)",
                                (host, batch_path.name[:80], "batch_id_conflict", now_iso),
                            )
                            conn.execute(
                                """
                                INSERT INTO ingestion_health(host, total_invalid_batches)
                                VALUES(?, 1)
                                ON CONFLICT(host) DO UPDATE SET
                                    total_invalid_batches = total_invalid_batches + 1
                                """,
                                (host,),
                            )
                            if prune_processed:
                                quarantine = ensure_private_dir(inbox_dir / ".quarantine" / host)
                                with contextlib.suppress(OSError):
                                    os.replace(batch_path, quarantine / batch_path.name)
                        continue

                    b_inserted = 0
                    b_dups = 0
                    for event in batch["events"]:
                        flags = event.get("flags") or {}
                        if (
                            event.get("source") == "improvement_loop"
                            or flags.get("improvement_self") is True
                        ):
                            events_excluded_self += 1
                            continue
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO events(
                                event_key, host, source_rev, run_id, generation, worker_id,
                                step_id, seq, t_rel_ms, mono_ms, event, event_bucket,
                                tool_family, tool, outcome, reason, code, error_code,
                                error_kind, decision, join_outcome, route, cost_basis,
                                cache_outcome, wake_source, coverage_tier, resource, source,
                                input_kind, path_kind, provider, state, refusal_limit, clock,
                                model_class, metrics_json, flags_json, source_ts, received_ts,
                                day_bucket, batch_id
                            ) VALUES (
                                ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                            )
                            """,
                            (
                                event["event_key"],
                                event["host"],
                                event["source_rev"],
                                event["run"],
                                event["generation"],
                                event.get("worker"),
                                event.get("step_id"),
                                event["seq"],
                                event.get("t_rel_ms"),
                                event["mono_ms"],
                                event["event"],
                                event["event_bucket"],
                                event.get("tool_family"),
                                event.get("tool"),
                                event.get("outcome"),
                                event.get("reason"),
                                event.get("code"),
                                event.get("error_code"),
                                event.get("error_kind"),
                                event.get("decision"),
                                event.get("join_outcome"),
                                event.get("route"),
                                event.get("cost_basis"),
                                event.get("cache_outcome"),
                                event.get("wake_source"),
                                event.get("coverage_tier"),
                                event.get("resource"),
                                event.get("source"),
                                event.get("input_kind"),
                                event.get("path_kind"),
                                event.get("provider"),
                                event.get("state"),
                                event.get("refusal_limit"),
                                event.get("clock"),
                                event.get("model_class"),
                                json.dumps(
                                    event.get("metrics") or {},
                                    sort_keys=True,
                                    separators=(",", ":"),
                                ),
                                json.dumps(flags, sort_keys=True, separators=(",", ":")),
                                event["captured_at"],
                                now_iso,
                                event["day_bucket"],
                                batch_id,
                            ),
                        )
                        if cur.rowcount > 0:
                            b_inserted += 1
                            affected.add((event["host"], event["run"], int(event["generation"])))
                        else:
                            b_dups += 1

                    conn.execute(
                        """
                        INSERT INTO processed_batches(
                            batch_id, host, batch_sha256, source_created_at, received_at,
                            processed_at, event_count, inserted_count, duplicate_count, status
                        ) VALUES (?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            batch_id,
                            host,
                            digest,
                            batch["created_at"],
                            now_iso,
                            now_iso,
                            len(batch["events"]),
                            b_inserted,
                            b_dups,
                            "processed",
                        ),
                    )
                    conn.execute(
                        """
                        INSERT INTO ingestion_health(
                            host, last_sync_at, last_batch_id, total_batches, total_events,
                            total_duplicates, gaps, malformed, dropped_overflow,
                            unknown_events, pruned_files, replaced_files, backfill_truncated
                        ) VALUES (?,?,?,1,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(host) DO UPDATE SET
                            last_sync_at = excluded.last_sync_at,
                            last_batch_id = excluded.last_batch_id,
                            total_batches = total_batches + 1,
                            total_events = total_events + excluded.total_events,
                            total_duplicates = total_duplicates + excluded.total_duplicates,
                            gaps = MAX(gaps, excluded.gaps),
                            malformed = MAX(malformed, excluded.malformed),
                            dropped_overflow = MAX(dropped_overflow, excluded.dropped_overflow),
                            unknown_events = MAX(unknown_events, excluded.unknown_events),
                            pruned_files = MAX(pruned_files, excluded.pruned_files),
                            replaced_files = MAX(replaced_files, excluded.replaced_files),
                            backfill_truncated = MAX(backfill_truncated, excluded.backfill_truncated)
                        """,
                        (
                            host,
                            now_iso,
                            batch_id,
                            b_inserted,
                            b_dups,
                            int(health.get("gaps", 0)),
                            int(health.get("malformed", 0)),
                            int(health.get("dropped_overflow", 0)),
                            int(health.get("unknown_events", 0)),
                            int(health.get("pruned_files", 0)),
                            int(health.get("replaced_files", 0)),
                            int(health.get("backfill_truncated", 0)),
                        ),
                    )
                    events_inserted += b_inserted
                    events_duplicate += b_dups
                    batches_processed += 1
                    if affected:
                        pending_row = conn.execute(
                            "SELECT value_json FROM control_flags WHERE key = 'pending_recompute'"
                        ).fetchone()
                        existing_pending: set[tuple[str, str, int]] = set()
                        if pending_row is not None:
                            with contextlib.suppress(json.JSONDecodeError, ValueError, TypeError):
                                for item in json.loads(str(pending_row["value_json"])):
                                    if isinstance(item, list) and len(item) == 3:
                                        existing_pending.add(
                                            (str(item[0]), str(item[1]), int(item[2]))
                                        )
                        merged_pending = sorted(existing_pending | affected)
                        conn.execute(
                            "INSERT OR REPLACE INTO control_flags(key, value_json, updated_at) VALUES(?,?,?)",
                            (
                                "pending_recompute",
                                json.dumps(
                                    [[h, r, g] for h, r, g in merged_pending],
                                    separators=(",", ":"),
                                ),
                                now_iso,
                            ),
                        )

                # Prune inbox file ONLY after durable SQLite commit.
                if prune_processed:
                    with contextlib.suppress(OSError):
                        batch_path.unlink()
                        pruned_files += 1

        return IngestResult(
            batches_seen=batches_seen,
            batches_processed=batches_processed,
            batches_duplicate=batches_duplicate,
            batches_invalid=batches_invalid,
            events_inserted=events_inserted,
            events_duplicate=events_duplicate,
            events_excluded_self=events_excluded_self,
            affected_runs=tuple(sorted(affected)),
            pruned_batch_files=pruned_files,
        )

    def prune_retention(
        self,
        *,
        event_retention_days: int = DEFAULT_EVENT_RETENTION_DAYS,
        aggregate_retention_days: int = DEFAULT_AGGREGATE_RETENTION_DAYS,
        now_utc: datetime | None = None,
    ) -> PruneResult:
        """Delete raw sanitized events older than *event_retention_days* and compact buckets older than *aggregate_retention_days*."""
        ref = now_utc or datetime.now(UTC)
        event_cutoff_iso = (ref - timedelta(days=event_retention_days)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        agg_cutoff_day = (ref - timedelta(days=aggregate_retention_days)).strftime("%Y-%m-%d")
        with self.transaction() as conn:
            ev = conn.execute("DELETE FROM events WHERE source_ts < ?", (event_cutoff_iso,))
            bk = conn.execute("DELETE FROM time_buckets WHERE day_bucket < ?", (agg_cutoff_day,))
            conn.execute("DELETE FROM run_summaries WHERE day_bucket < ?", (agg_cutoff_day,))
        return PruneResult(
            deleted_events=int(ev.rowcount or 0),
            deleted_buckets=int(bk.rowcount or 0),
        )

    def get_flag(self, key: str, default: Any = None) -> Any:
        row = self._conn.execute(
            "SELECT value_json FROM control_flags WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return default
        try:
            return json.loads(str(row["value_json"]))
        except json.JSONDecodeError:
            return default

    def set_flag(self, key: str, value: Any) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO control_flags(key, value_json, updated_at) VALUES(?,?,?)",
                (key, json.dumps(value, sort_keys=True, separators=(",", ":")), utc_now_iso()),
            )

    def get_pending_recompute(self) -> set[tuple[str, str, int]]:
        raw = self.get_flag("pending_recompute", [])
        result: set[tuple[str, str, int]] = set()
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, list) and len(item) == 3:
                    with contextlib.suppress(ValueError, TypeError):
                        result.add((str(item[0]), str(item[1]), int(item[2])))
        return result

    def clear_pending_recompute(self, completed: Iterable[tuple[str, str, int]]) -> None:
        done = set(completed)
        if not done:
            return
        remaining = sorted(self.get_pending_recompute() - done)
        self.set_flag("pending_recompute", [[h, r, g] for h, r, g in remaining])

    def is_disabled(self) -> bool:
        return bool(self.get_flag("disabled", False)) or (self.db_path.parent / "DISABLED").exists()

    def set_disabled(self, disabled: bool) -> None:
        self.set_flag("disabled", bool(disabled))
        sentinel = self.db_path.parent / "DISABLED"
        if disabled:
            sentinel.write_text(f"disabled_at={utc_now_iso()}\n", encoding="utf-8")
            with contextlib.suppress(OSError):
                os.chmod(sentinel, FILE_MODE)
        else:
            with contextlib.suppress(FileNotFoundError):
                sentinel.unlink()

    def list_health(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM ingestion_health ORDER BY host").fetchall()
        return [dict(r) for r in rows]

    def list_candidates(self, *, limit: int = 50) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM candidates ORDER BY id DESC LIMIT ?", (max(1, limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    def list_patterns(self, *, min_runs: int = 1) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM patterns WHERE distinct_run_count >= ? ORDER BY distinct_run_count DESC, pattern_id",
            (min_runs,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_summary_counts(self) -> dict[str, int]:
        def _count(table: str) -> int:
            row = self._conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
            return int(row["n"]) if row else 0

        return {
            "events": _count("events"),
            "processed_batches": _count("processed_batches"),
            "invalid_batches": _count("invalid_batches"),
            "run_summaries": _count("run_summaries"),
            "time_buckets": _count("time_buckets"),
            "patterns": _count("patterns"),
            "candidates": _count("candidates"),
        }
