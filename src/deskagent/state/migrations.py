"""Transactional SQLite schema migrations for the recovery journal.

Schema version is tracked with SQLite's ``PRAGMA user_version``. Each
migration runs inside a single ``BEGIN IMMEDIATE`` transaction; a failure
rolls the whole migration back, including the user_version bump, so a crash
or failing statement never leaves a partially migrated database.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from ..contracts.errors import DeskAgentError, ErrorCode

__all__ = [
    "MIGRATIONS",
    "SCHEMA_VERSION",
    "Migration",
    "MigrationError",
    "apply_migrations",
    "current_version",
]


class MigrationError(DeskAgentError):
    """Schema migration failed or the database version is unsupported."""

    code = ErrorCode.INVALID


@dataclass(frozen=True)
class Migration:
    """One ordered, forward-only schema migration."""

    version: int
    name: str
    statements: tuple[str, ...]


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        version=1,
        name="initial_receipts_events_usage",
        statements=(
            """
            CREATE TABLE runs (
                id TEXT PRIMARY KEY,
                scope_hash TEXT NOT NULL,
                profile TEXT NOT NULL,
                policy_rev INTEGER NOT NULL CHECK (policy_rev >= 0),
                state TEXT NOT NULL,
                epoch INTEGER NOT NULL CHECK (epoch >= 0),
                started_utc TEXT NOT NULL,
                ended_utc TEXT,
                terminal_code TEXT
            )
            """,
            "CREATE INDEX runs_scope_idx ON runs(scope_hash, id)",
            """
            CREATE TABLE actions (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL CHECK (seq >= 1),
                op TEXT NOT NULL,
                lane TEXT NOT NULL,
                target_ref TEXT NOT NULL,
                request_digest TEXT,
                external_key TEXT,
                state TEXT NOT NULL,
                check_ref TEXT,
                started_ns INTEGER NOT NULL CHECK (started_ns >= 0),
                ended_ns INTEGER,
                UNIQUE(run_id, seq)
            )
            """,
            "CREATE INDEX actions_run_state_idx ON actions(run_id, state)",
            """
            CREATE UNIQUE INDEX actions_run_external_key_idx
            ON actions(run_id, external_key)
            WHERE external_key IS NOT NULL
            """,
            """
            CREATE TABLE events (
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                seq INTEGER NOT NULL CHECK (seq >= 1),
                kind TEXT NOT NULL,
                offset_ns INTEGER NOT NULL CHECK (offset_ns >= 0),
                fields_json TEXT NOT NULL,
                PRIMARY KEY (run_id, seq)
            )
            """,
            "CREATE INDEX events_run_idx ON events(run_id)",
            """
            CREATE TABLE usage (
                run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                request_id TEXT PRIMARY KEY,
                model TEXT NOT NULL,
                effort TEXT NOT NULL,
                fresh INTEGER CHECK (fresh IS NULL OR fresh >= 0),
                cache_write_5m INTEGER CHECK (cache_write_5m IS NULL OR cache_write_5m >= 0),
                cache_read INTEGER CHECK (cache_read IS NULL OR cache_read >= 0),
                output INTEGER CHECK (output IS NULL OR output >= 0),
                cost_micro_usd INTEGER NOT NULL CHECK (cost_micro_usd >= 0),
                rate_rev TEXT NOT NULL,
                estimated INTEGER NOT NULL CHECK (estimated IN (0, 1))
            )
            """,
            "CREATE INDEX usage_run_idx ON usage(run_id)",
        ),
    ),
)

SCHEMA_VERSION = max(migration.version for migration in MIGRATIONS)


def current_version(connection: sqlite3.Connection) -> int:
    """Return the database's current ``user_version``."""
    row = connection.execute("PRAGMA user_version").fetchone()
    if row is None:
        raise MigrationError("unable to read schema version")
    version = row[0]
    if type(version) is not int or version < 0:
        raise MigrationError("invalid schema version stored in database")
    return version


def _validate_migration_chain(migrations: Sequence[Migration]) -> tuple[Migration, ...]:
    ordered = tuple(sorted(migrations, key=lambda item: item.version))
    expected = 1
    seen_names: set[str] = set()
    for migration in ordered:
        if migration.version != expected:
            raise MigrationError("migrations must be numbered consecutively from 1")
        if not migration.name or migration.name in seen_names:
            raise MigrationError("migration names must be non-empty and unique")
        if not migration.statements:
            raise MigrationError("migration must contain at least one statement")
        seen_names.add(migration.name)
        expected += 1
    return ordered


def apply_migrations(
    connection: sqlite3.Connection,
    migrations: Sequence[Migration] | None = None,
) -> int:
    """Apply pending migrations atomically and return the resulting version.

    ``migrations`` defaults to :data:`MIGRATIONS`; tests may inject a custom
    chain to prove rollback behavior. The connection must not already be in a
    transaction.
    """
    chain = _validate_migration_chain(MIGRATIONS if migrations is None else migrations)
    target = chain[-1].version if chain else 0
    if connection.in_transaction:
        raise MigrationError("migrations require a connection outside a transaction")
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.Error as exc:
        raise MigrationError("unable to acquire migration transaction") from exc

    try:
        version = current_version(connection)
        if version > target:
            raise MigrationError(
                f"database schema version {version} is newer than supported version {target}"
            )
        for migration in chain:
            if migration.version <= version:
                continue
            for statement in migration.statements:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {int(migration.version)}")
            version = migration.version
        connection.execute("COMMIT")
        return version
    except MigrationError:
        _rollback(connection)
        raise
    except sqlite3.Error as exc:
        _rollback(connection)
        raise MigrationError(f"schema migration failed: {exc}") from exc
    except BaseException:
        _rollback(connection)
        raise


def _rollback(connection: sqlite3.Connection) -> None:
    try:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass
