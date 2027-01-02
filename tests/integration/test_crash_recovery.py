"""Ticket 04 offline integration tests: recovery journal, billing and privacy.

All tests use isolated temporary directories, injected ``FakeKeychain``
instances and deterministic clocks. Subprocess crash/race tests use bounded
timeouts and never touch ambient credentials, a display or live services.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from deskagent.contracts import Intent, Scope, format_rfc3339_utc, new_uuid4, parse_rfc3339_utc
from deskagent.state import (
    DEFAULT_MAX_ACTIVE_NS,
    DEFAULT_MAX_PRIMITIVES,
    DEFAULT_MAX_PROVIDER_REQUESTS,
    DEFAULT_TASK_CAP_MICRO_USD,
    JOURNAL_DIGEST_KEY_NAME,
    LONG_CONTEXT_RATE_REV,
    RATE_REV,
    ActionState,
    BudgetCaps,
    BudgetExceeded,
    BudgetTracker,
    ConflictingUnresolvedWrite,
    DiskFullError,
    EventValidationError,
    FakeKeychain,
    IndependentReadBackRequired,
    InvalidEvidenceError,
    Journal,
    JournalError,
    Keychain,
    KeychainError,
    LinuxSecretToolKeychainBackend,
    MacOSKeychainBackend,
    ManualReconciliationRequired,
    MetricsError,
    Migration,
    MigrationError,
    ProviderTiming,
    Receipt,
    ReceiptNotFoundError,
    ReceiptStateError,
    Stage,
    StateConflictError,
    StorageError,
    SystemKeychain,
    TimingRecorder,
    UnresolvedReviewRequired,
    UnsafePathError,
    UnsafePermissionsError,
    UnsupportedIdempotencyKey,
    UpperBound,
    UsageConflictError,
    UsageValidationError,
    apply_migrations,
    compute_cost,
    current_version,
    disable_core_dumps,
    disable_sdk_debug_logging,
)
from deskagent.state.budget import (
    BudgetError,
    normalize_usage,
    rates_for_prompt,
)
from deskagent.state.db import prepare_state_directory, private_temp_dir, secure_file_check

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"

RUN_ID = "11111111-1111-4111-8111-111111111111"
RUN_ID_2 = "22222222-2222-4222-a222-222222222222"
RUN_ID_3 = "33333333-3333-4333-9333-333333333333"
RUN_ID_4 = "44444444-4444-4444-b444-444444444444"
SCOPE_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER_SCOPE_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
ACTION_ID = "cccccccc-cccc-4ccc-9ccc-cccccccccccc"
CANARY = "CANARY-RAW-SECRET-7f3a9b2c-DO-NOT-PERSIST"
FIXED_UTC = datetime(2026, 6, 30, 12, 0, 0, tzinfo=UTC)


class _StepClock:
    """Deterministic non-decreasing monotonic nanosecond clock."""

    def __init__(self, start: int = 0) -> None:
        self.value = start

    def now_ns(self) -> int:
        return self.value

    def advance(self, delta_ns: int) -> int:
        assert delta_ns >= 0
        self.value += delta_ns
        return self.value


class _WallClock:
    """Mutable wall clock used to force backwards UTC time transitions."""

    def __init__(self, current: datetime) -> None:
        self.current = current

    def now(self) -> datetime:
        return self.current


def _scope_model(scope_id: str = SCOPE_ID) -> Scope:
    return Scope.model_validate(
        {
            "v": 1,
            "id": scope_id,
            "account": "acct-1",
            "roots": ["/work"],
            "origins": ["https://example.com"],
            "windows": ["win:1"],
            "policy_rev": 1,
        }
    )


def _intent(
    *,
    action_id: str | None = None,
    run_id: str = RUN_ID,
    scope_id: str = SCOPE_ID,
    target: str = "n4",
    op: str = "click",
    lane: str = "browser",
    bindings: Mapping[str, Any] | None = None,
    effect: str | None = None,
    revision: int = 0,
    epoch: int = 0,
    deadline_ns: int = 1_000,
) -> Intent:
    if effect is None:
        effect = "read" if op == "inspect" else "draft" if op == "fill" else "commit"
    return Intent.model_validate(
        {
            "run_id": run_id,
            "action_id": action_id or new_uuid4(),
            "epoch": epoch,
            "lane": lane,
            "op": op,
            "target": target,
            "bindings": dict(bindings or {"value": "hello"}),
            "scope_id": scope_id,
            "revision": revision,
            "before": [],
            "after": [],
            "effect": effect,
            "deadline_ns": deadline_ns,
        }
    )


def _journal(
    data_dir: Path,
    *,
    keychain: Keychain | None = None,
    mono_ns: Callable[[], int] | None = None,
    utc_now: Callable[[], datetime] | None = None,
    allowed_roots: tuple[Path, ...] = (),
    privacy_hardening: bool = True,
) -> Journal:
    return Journal(
        data_dir=data_dir,
        allowed_roots=allowed_roots,
        keychain=keychain if keychain is not None else FakeKeychain(),
        mono_ns=mono_ns,
        utc_now=utc_now,
        privacy_hardening=privacy_hardening,
    )


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(SRC_DIR) if not existing else f"{SRC_DIR}{os.pathsep}{existing}"
    return env


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _wait_for_marker(
    proc: subprocess.Popen[str],
    marker: Path,
    *,
    timeout_s: float = 15.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while not marker.exists():
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            pytest.fail(
                f"child exited before marker: rc={proc.returncode} stdout={out!r} stderr={err!r}"
            )
        if time.monotonic() >= deadline:
            out, err = ("", "")
            if proc.poll() is None:
                os.kill(proc.pid, signal.SIGKILL)
            try:
                out, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            pytest.fail(f"child did not write marker in time: stdout={out!r} stderr={err!r}")
        time.sleep(0.01)


def _verify_receipt(journal: Journal, *, run_id: str, scope_id: str = SCOPE_ID, target: str) -> str:
    receipt = journal.begin(_intent(run_id=run_id, scope_id=scope_id, target=target))
    journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)
    journal.advance(
        receipt.id,
        ActionState.ISSUING,
        ActionState.VERIFIED,
        {"read_back": True, "evidence_ref": f"ev-{receipt.id[:8]}", "outcome": "verified"},
    )
    return receipt.id


def _fail_receipt(journal: Journal, *, run_id: str, scope_id: str = SCOPE_ID, target: str) -> str:
    receipt = journal.begin(_intent(run_id=run_id, scope_id=scope_id, target=target))
    journal.advance(receipt.id, ActionState.PREPARED, ActionState.ISSUING)
    journal.advance(
        receipt.id,
        ActionState.ISSUING,
        ActionState.FAILED,
        {"read_back": True, "evidence_ref": f"ev-{receipt.id[:8]}", "outcome": "failed"},
    )
    return receipt.id


# ---------------------------------------------------------------------------
# 1. Storage, permissions, SQLite setup, migrations and temporary state
# ---------------------------------------------------------------------------


def test_state_directory_owner_only_files_and_sqlite_pragmas(tmp_path: Path) -> None:
    data_dir = tmp_path / "state"
    journal = _journal(data_dir)
    try:
        receipt = journal.begin(_intent())
        journal.advance(receipt.id, "PREPARED", "ISSUING")
        journal.emit("capture", {"stage": "capture", "duration_ns": 5})
        with journal.db.read_snapshot() as conn:

            def pragma(name: str) -> Any:
                row = conn.execute(f"PRAGMA {name}").fetchone()
                assert row is not None, name
                return row[0]

            assert str(pragma("journal_mode")).lower() == "wal"
            assert pragma("synchronous") == 2  # FULL
            assert pragma("foreign_keys") == 1
            assert pragma("busy_timeout") == 1000
            assert pragma("user_version") == 1
            assert pragma("temp_store") == 2  # MEMORY
            assert pragma("secure_delete") == 1

        if os.name == "posix":
            assert _mode(journal.data_dir) == 0o700
            assert _mode(journal.tmp_dir) == 0o700
            assert _mode(journal.db_path) == 0o600
            wal_path = Path(f"{journal.db_path}-wal")
            shm_path = Path(f"{journal.db_path}-shm")
            assert wal_path.exists()
            assert shm_path.exists()
            for path in journal.data_dir.rglob("*"):
                if path.is_dir():
                    assert _mode(path) == 0o700, path.name
                elif path.is_file():
                    assert _mode(path) == 0o600, path.name
            secure_file_check(journal.data_dir, directory=True)
            secure_file_check(journal.db_path, directory=False)
    finally:
        journal.close()


def test_foreign_keys_reject_orphan_action(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        with pytest.raises(JournalError) as excinfo, journal.db.write_transaction() as conn:
            conn.execute(
                "INSERT INTO actions(id, run_id, seq, op, lane, target_ref, state, "
                "started_ns) VALUES (?, ?, 1, 'click', 'browser', 'n4', 'PREPARED', 1)",
                (ACTION_ID, "99999999-9999-4999-8999-999999999999"),
            )
        assert excinfo.value is not None
        assert journal.list_receipts() == []
    finally:
        journal.close()


def test_unsafe_permissions_symlinks_and_workspace_roots_are_refused(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    with pytest.raises(UnsafePathError):
        _journal(workspace / "state", allowed_roots=(workspace,))
    assert not (workspace / "state").exists()
    with pytest.raises(UnsafePathError):
        _journal(workspace, allowed_roots=(workspace,))

    real_state = tmp_path / "real-state"
    real_state.mkdir(mode=0o700)
    link = tmp_path / "state-link"
    link.symlink_to(real_state, target_is_directory=True)
    with pytest.raises(UnsafePathError):
        _journal(link)

    symlink_db_root = tmp_path / "symlink-db-root"
    symlink_db_root.mkdir(mode=0o700)
    external_db = tmp_path / "external.sqlite3"
    external_db.write_bytes(b"")
    if os.name == "posix":
        os.chmod(external_db, 0o600)
    (symlink_db_root / "journal.sqlite3").symlink_to(external_db)
    with pytest.raises(UnsafePathError):
        _journal(symlink_db_root)

    if os.name == "posix":
        unsafe_dir = tmp_path / "unsafe-dir"
        unsafe_dir.mkdir()
        os.chmod(unsafe_dir, 0o755)
        try:
            with pytest.raises(UnsafePermissionsError):
                _journal(unsafe_dir)
            assert _mode(unsafe_dir) == 0o755  # refused, never repaired
        finally:
            os.chmod(unsafe_dir, 0o700)

        unsafe_file_root = tmp_path / "unsafe-file-root"
        unsafe_file_root.mkdir()
        os.chmod(unsafe_file_root, 0o700)
        unsafe_db = unsafe_file_root / "journal.sqlite3"
        unsafe_db.write_bytes(b"")
        os.chmod(unsafe_db, 0o644)
        try:
            with pytest.raises(UnsafePermissionsError):
                _journal(unsafe_file_root)
            assert _mode(unsafe_db) == 0o644
        finally:
            os.chmod(unsafe_db, 0o600)

    sidecar_root = tmp_path / "sidecar-root"
    sidecar_root.mkdir(mode=0o700)
    journal = _journal(sidecar_root)
    journal.close()
    sidecar_target = tmp_path / "sidecar-target"
    sidecar_target.write_bytes(b"")
    if os.name == "posix":
        os.chmod(sidecar_target, 0o600)
    sidecar_link = Path(f"{sidecar_root / 'journal.sqlite3'}-wal")
    if sidecar_link.exists() or sidecar_link.is_symlink():
        sidecar_link.unlink()
    sidecar_link.symlink_to(sidecar_target)
    with pytest.raises(UnsafePathError):
        _journal(sidecar_root)


def test_migration_failure_rolls_back_schema_and_version(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "migration.sqlite3")
    try:
        base = Migration(
            version=1,
            name="base",
            statements=("CREATE TABLE first_table (id INTEGER PRIMARY KEY)",),
        )
        broken = Migration(
            version=2,
            name="broken",
            statements=(
                "CREATE TABLE second_table (id INTEGER PRIMARY KEY)",
                "INSERT INTO missing_table VALUES (1)",
            ),
        )
        with pytest.raises(MigrationError):
            apply_migrations(connection, (base, broken))
        assert current_version(connection) == 0
        names = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "first_table" not in names
        assert "second_table" not in names

        assert apply_migrations(connection, (base,)) == 1
        assert current_version(connection) == 1
        with pytest.raises(MigrationError):
            apply_migrations(connection, (base, broken))
        assert current_version(connection) == 1
        names = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "first_table" in names
        assert "second_table" not in names

        connection.execute("PRAGMA user_version = 99")
        with pytest.raises(MigrationError):
            apply_migrations(connection, (base, broken))
    finally:
        connection.close()


def test_temporary_state_stays_outside_workspace_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir(mode=0o700)
    data_dir = tmp_path / "state"
    journal = _journal(data_dir, allowed_roots=(workspace,))
    try:
        assert journal.data_dir.resolve() != workspace.resolve()
        assert not journal.data_dir.resolve().is_relative_to(workspace.resolve())
        assert journal.tmp_dir == data_dir / "tmp"
        assert not journal.tmp_dir.resolve().is_relative_to(workspace.resolve())
        if os.name == "posix":
            assert _mode(journal.tmp_dir) == 0o700
        with journal.db.read_snapshot() as conn:
            row = conn.execute("PRAGMA temp_store").fetchone()
            assert row is not None and row[0] == 2
        state_dir = prepare_state_directory(data_dir, allowed_roots=(workspace,))
        assert private_temp_dir(state_dir, allowed_roots=(workspace,)) == journal.tmp_dir
        with pytest.raises(UnsafePathError):
            private_temp_dir(state_dir, allowed_roots=(data_dir,))
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 2. Receipts, CAS, recovery, idempotency, evidence allowlist
# ---------------------------------------------------------------------------


def test_receipt_lifecycle_cas_events_and_evidence_gate(tmp_path: Path) -> None:
    clock = _StepClock(1_000)
    journal = _journal(tmp_path / "state", mono_ns=clock.now_ns)
    try:
        intent = _intent(action_id=ACTION_ID)
        receipt = journal.begin(intent, profile="base", policy_rev=2)
        assert receipt.id == ACTION_ID
        assert receipt.run_id == RUN_ID
        assert receipt.seq == 1
        assert receipt.op == "click"
        assert receipt.lane == "browser"
        assert receipt.target_ref == "n4"
        assert receipt.state is ActionState.PREPARED
        assert receipt.request_digest is not None
        assert receipt.external_key is None
        assert receipt.check_ref is None
        assert receipt.ended_ns is None
        assert journal.get_receipt(receipt.id) == receipt
        assert journal.list_receipts(intent.run_id) == [receipt]

        with pytest.raises(ReceiptStateError):
            journal.advance(receipt.id, "PREPARED", "ACK")
        assert journal.get_receipt(receipt.id).state is ActionState.PREPARED

        clock.advance(10)
        issuing = journal.advance(receipt.id, "PREPARED", "ISSUING")
        assert issuing.state is ActionState.ISSUING
        with pytest.raises(StateConflictError):
            journal.advance(receipt.id, "PREPARED", "ISSUING")
        with pytest.raises(StateConflictError):
            journal.advance(receipt.id, "PREPARED", "FAILED")
        assert journal.get_receipt(receipt.id).state is ActionState.ISSUING

        clock.advance(10)
        acked = journal.advance(receipt.id, "ISSUING", "ACK", {"code": "OK", "effect": "confirmed"})
        assert acked.state is ActionState.ACK
        assert acked.ended_ns is None
        for bad_evidence in (
            None,
            {},
            {"code": "OK"},
            {"read_back": True},
            {"evidence_ref": "ev-1"},
            {"independent": False, "evidence_ref": "ev-1"},
        ):
            with pytest.raises(IndependentReadBackRequired):
                journal.advance(receipt.id, "ACK", "VERIFIED", bad_evidence)
        assert journal.get_receipt(receipt.id).state is ActionState.ACK

        clock.advance(10)
        verified = journal.advance(
            receipt.id,
            "ACK",
            "VERIFIED",
            {"read_back": True, "evidence_ref": "ev-1", "outcome": "verified"},
        )
        assert verified.state is ActionState.VERIFIED
        assert verified.is_terminal and verified.resolved and not verified.unresolved
        assert verified.check_ref == "ev-1"
        assert verified.ended_ns is not None
        with pytest.raises(ReceiptStateError):
            journal.advance(receipt.id, "VERIFIED", "FAILED")
        with pytest.raises(StateConflictError):
            journal.advance(receipt.id, "ISSUING", "ACK")

        second = journal.begin(_intent(target="n5"))
        assert second.seq == 2
        journal.advance(second.id, "PREPARED", "ISSUING")
        journal.advance(
            second.id,
            "ISSUING",
            "UNCERTAIN",
            {"reason": "transport_failure", "outcome": "uncertain"},
        )
        with pytest.raises(IndependentReadBackRequired):
            journal.advance(second.id, "UNCERTAIN", "FAILED", {"reason": "transport_failure"})
        failed = journal.advance(
            second.id,
            "UNCERTAIN",
            "FAILED",
            {"independent_read_back": True, "check_ref": "ev-2", "reason": "transport_failure"},
        )
        assert failed.state is ActionState.FAILED
        assert failed.check_ref == "ev-2"
        assert failed.ended_ns is not None

        events = journal.events(intent.run_id)
        assert all(event.kind == "action_transition" for event in events)
        assert [(event.fields["from_state"], event.fields["to_state"]) for event in events] == [
            ("PREPARED", "ISSUING"),
            ("ISSUING", "ACK"),
            ("ACK", "VERIFIED"),
            ("PREPARED", "ISSUING"),
            ("ISSUING", "UNCERTAIN"),
            ("UNCERTAIN", "FAILED"),
        ]
        offsets = [event.offset_ns for event in events]
        assert offsets == sorted(offsets)
        assert [event.seq for event in events] == list(range(1, len(events) + 1))
    finally:
        journal.close()


@pytest.mark.parametrize("start_state", ["ISSUING", "ACK", "UNCERTAIN"])
@pytest.mark.parametrize("terminal", ["VERIFIED", "FAILED"])
def test_terminal_from_unresolved_requires_independent_read_back(
    tmp_path: Path, start_state: str, terminal: str
) -> None:
    journal = _journal(tmp_path / "state")
    try:
        run_id = new_uuid4()
        receipt = journal.begin(_intent(run_id=run_id, target="n4"))
        journal.advance(receipt.id, "PREPARED", "ISSUING")
        if start_state == "ACK":
            journal.advance(receipt.id, "ISSUING", "ACK", {"code": "OK", "effect": "confirmed"})
        elif start_state == "UNCERTAIN":
            journal.advance(
                receipt.id,
                "ISSUING",
                "UNCERTAIN",
                {"reason": "transport_failure", "outcome": "uncertain"},
            )
        with pytest.raises(IndependentReadBackRequired):
            journal.advance(
                receipt.id,
                start_state,
                terminal,
                {"read_back": True, "outcome": terminal.lower()},
            )
        with pytest.raises(IndependentReadBackRequired):
            journal.advance(
                receipt.id,
                start_state,
                terminal,
                {"evidence_ref": "ev-read", "outcome": terminal.lower()},
            )
        assert journal.get_receipt(receipt.id).state is ActionState(start_state)
        resolved = journal.advance(
            receipt.id,
            start_state,
            terminal,
            {
                "read_back": True,
                "evidence_ref": f"ev-{terminal.lower()}",
                "outcome": terminal.lower(),
            },
        )
        assert resolved.state is ActionState(terminal)
        assert resolved.check_ref == f"ev-{terminal.lower()}"
    finally:
        journal.close()


def test_blocked_requires_explicit_operator_review(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        blocked = journal.begin(_intent(target="n4"))
        journal.advance(blocked.id, "PREPARED", "ISSUING")
        journal.advance(
            blocked.id,
            "ISSUING",
            "BLOCKED",
            {"reason": "sensitive_payload_required"},
        )
        assert journal.get_receipt(blocked.id).state is ActionState.BLOCKED

        for bad_evidence in (
            {"read_back": True, "evidence_ref": "ev-1", "outcome": "verified"},
            {"operator_review": True, "outcome": "verified"},
            {"operator_review": False, "evidence_ref": "ev-1", "outcome": "verified"},
        ):
            with pytest.raises(ManualReconciliationRequired):
                journal.advance(blocked.id, "BLOCKED", "VERIFIED", bad_evidence)
        assert journal.get_receipt(blocked.id).state is ActionState.BLOCKED

        resolved = journal.advance(
            blocked.id,
            "BLOCKED",
            "VERIFIED",
            {
                "operator_resolved": True,
                "evidence_ref": "ev-review",
                "outcome": "verified",
            },
        )
        assert resolved.state is ActionState.VERIFIED
        assert resolved.check_ref == "ev-review"

        other = journal.begin(_intent(target="n5"))
        journal.advance(other.id, "PREPARED", "ISSUING")
        journal.advance(
            other.id,
            "ISSUING",
            "BLOCKED",
            {"reason": "unrecoverable_without_sensitive_payload"},
        )
        failed = journal.advance(
            other.id,
            "BLOCKED",
            "FAILED",
            {"operator_review": True, "evidence_ref": "ev-fail", "outcome": "failed"},
        )
        assert failed.state is ActionState.FAILED
    finally:
        journal.close()


@pytest.mark.parametrize(
    ("phase", "expected_state"),
    [
        ("prepared", ActionState.PREPARED),
        ("issuing", ActionState.ISSUING),
        ("ack", ActionState.ACK),
        ("uncertain", ActionState.UNCERTAIN),
        ("uncommitted", ActionState.PREPARED),
    ],
)
def test_sigkill_worker_recovers_committed_wal_state(
    tmp_path: Path, phase: str, expected_state: ActionState
) -> None:
    data_dir = tmp_path / "state"
    marker = tmp_path / "ready"
    worker = textwrap.dedent(
        """\
        import sys
        import time
        from pathlib import Path

        from deskagent.contracts import Intent
        from deskagent.state import FakeKeychain, Journal

        data_dir, marker, phase, run_id, action_id, scope_id = sys.argv[1:7]
        intent = Intent.model_validate(
            {
                "run_id": run_id,
                "action_id": action_id,
                "epoch": 0,
                "lane": "browser",
                "op": "click",
                "target": "n4",
                "bindings": {"value": "hello"},
                "scope_id": scope_id,
                "revision": 0,
                "before": [],
                "after": [],
                "effect": "commit",
                "deadline_ns": 1000,
            }
        )
        journal = Journal(data_dir=data_dir, keychain=FakeKeychain())
        receipt = journal.begin(intent)
        if phase == "issuing":
            journal.advance(receipt.id, "PREPARED", "ISSUING")
        elif phase == "ack":
            journal.advance(receipt.id, "PREPARED", "ISSUING")
            journal.advance(
                receipt.id, "ISSUING", "ACK", {"code": "OK", "effect": "confirmed"}
            )
        elif phase == "uncertain":
            journal.advance(receipt.id, "PREPARED", "ISSUING")
            journal.advance(
                receipt.id,
                "ISSUING",
                "UNCERTAIN",
                {"reason": "transport_failure", "outcome": "uncertain"},
            )
        elif phase == "uncommitted":
            with journal.db.write_transaction() as conn:
                conn.execute(
                    "UPDATE actions SET state = 'ISSUING' WHERE id = ?", (receipt.id,)
                )
                Path(marker).write_text("ready", encoding="utf-8")
                time.sleep(60)
        Path(marker).write_text("ready", encoding="utf-8")
        time.sleep(60)
        """
    )
    action_id = new_uuid4()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            worker,
            str(data_dir),
            str(marker),
            phase,
            RUN_ID,
            action_id,
            SCOPE_ID,
        ],
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_marker(proc, marker)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)

    journal = _journal(data_dir)
    try:
        receipt = journal.get_receipt(action_id)
        assert receipt.state is expected_state
        events_before = journal.events(RUN_ID)
        if phase in {"prepared", "uncommitted"}:
            assert events_before == []

        report = journal.recover(SCOPE_ID)
        if expected_state is ActionState.PREPARED:
            assert [item.id for item in report.abandoned] == [action_id]
            assert report.unresolved == ()
            recovered = journal.get_receipt(action_id)
            assert recovered.state is ActionState.FAILED
            assert recovered.ended_ns is not None
            abandoned_events = [
                event
                for event in journal.events(RUN_ID)
                if event.kind == "action_transition"
                and event.fields.get("reason") == "abandoned_on_restart"
            ]
            assert len(abandoned_events) == 1
            assert abandoned_events[0].fields["from_state"] == "PREPARED"
            assert abandoned_events[0].fields["to_state"] == "FAILED"
        else:
            assert report.abandoned == ()
            assert [item.id for item in report.unresolved] == [action_id]
            assert journal.get_receipt(action_id).state is expected_state
            # Never auto-failed or replayed on restart.
            assert journal.get_receipt(action_id).is_terminal is False
    finally:
        journal.close()


def test_recover_abandons_only_prepared_and_preserves_unresolved(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        prepared = journal.begin(_intent(run_id=RUN_ID, target="n1"))

        issuing = journal.begin(_intent(run_id=RUN_ID_2, target="n2"))
        journal.advance(issuing.id, "PREPARED", "ISSUING")

        ack = journal.begin(_intent(run_id=RUN_ID_3, target="n3"))
        journal.advance(ack.id, "PREPARED", "ISSUING")
        journal.advance(ack.id, "ISSUING", "ACK", {"code": "OK", "effect": "confirmed"})

        uncertain = journal.begin(_intent(run_id=RUN_ID_4, target="n4"))
        journal.advance(uncertain.id, "PREPARED", "ISSUING")
        journal.advance(
            uncertain.id,
            "ISSUING",
            "UNCERTAIN",
            {"reason": "transport_failure", "outcome": "uncertain"},
        )

        blocked = journal.begin(_intent(run_id=new_uuid4(), target="n5"))
        journal.advance(blocked.id, "PREPARED", "ISSUING")
        journal.advance(
            blocked.id,
            "ISSUING",
            "BLOCKED",
            {"reason": "sensitive_payload_required"},
        )

        expected_unresolved = [issuing.id, ack.id, uncertain.id, blocked.id]
        assert [item.id for item in journal.unresolved(SCOPE_ID)] == expected_unresolved
        assert [
            item.id for item in journal.unresolved(_scope_model(SCOPE_ID))
        ] == expected_unresolved

        report = journal.recover(_scope_model(SCOPE_ID))
        assert [item.id for item in report.abandoned] == [prepared.id]
        assert report.abandoned[0].state is ActionState.FAILED
        assert [item.id for item in report.unresolved] == expected_unresolved
        assert journal.get_receipt(prepared.id).state is ActionState.FAILED
        for item_id, state in (
            (issuing.id, ActionState.ISSUING),
            (ack.id, ActionState.ACK),
            (uncertain.id, ActionState.UNCERTAIN),
            (blocked.id, ActionState.BLOCKED),
        ):
            assert journal.get_receipt(item_id).state is state

        second = journal.recover(SCOPE_ID)
        assert second.abandoned == ()
        assert [item.id for item in second.unresolved] == expected_unresolved

        extra = journal.begin(_intent(run_id=new_uuid4(), target="n6"))
        abandoned = journal.abandon_prepared(SCOPE_ID)
        assert [item.id for item in abandoned] == [extra.id]
        assert [item.id for item in journal.unresolved(SCOPE_ID)] == expected_unresolved
    finally:
        journal.close()


def test_begin_idempotent_action_id_and_external_key_rules(tmp_path: Path) -> None:
    keychain = FakeKeychain()
    journal = _journal(tmp_path / "state", keychain=keychain)
    try:
        intent = _intent(action_id=ACTION_ID)
        first = journal.begin(intent, profile="base", policy_rev=1)
        second = journal.begin(intent, profile="base", policy_rev=1)
        assert second == first
        assert len(journal.list_receipts(intent.run_id)) == 1
        assert journal.events(intent.run_id) == []

        with pytest.raises(StateConflictError):
            journal.begin(_intent(action_id=ACTION_ID, run_id=RUN_ID_2))
        with pytest.raises(StateConflictError):
            journal.begin(_intent(action_id=ACTION_ID, target="n5"))
        with pytest.raises(StateConflictError):
            journal.begin(_intent(action_id=ACTION_ID, bindings={"value": "different"}))
        assert len(journal.list_receipts()) == 1

        with pytest.raises(UnsupportedIdempotencyKey):
            journal.begin(_intent(target="n6"), external_key="email-send-1")
        with pytest.raises(UnsupportedIdempotencyKey):
            journal.begin(_intent(target="n7"), deduplicate=True)

        key_intent = _intent(target="n6", bindings={"value": "same"})
        deduped = journal.begin(key_intent, external_key="email-send-1", deduplicate=True)
        assert deduped.external_key == "email-send-1"
        assert deduped.seq == 2
        retry = journal.begin(
            _intent(target="n6", bindings={"value": "same"}),
            external_key="email-send-1",
            deduplicate=True,
        )
        assert retry.id == deduped.id
        assert retry.seq == deduped.seq
        assert retry.request_digest == deduped.request_digest
        assert len(journal.list_receipts(intent.run_id)) == 2
        with pytest.raises(StateConflictError):
            journal.begin(
                _intent(target="n7", bindings={"value": "other"}),
                external_key="email-send-1",
                deduplicate=True,
            )
    finally:
        journal.close()


def test_conflicting_unresolved_write_refused_until_resolved(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        first = journal.begin(_intent(action_id=ACTION_ID, run_id=RUN_ID, target="n4"))
        journal.advance(first.id, "PREPARED", "ISSUING")
        with pytest.raises(ConflictingUnresolvedWrite):
            journal.begin(_intent(run_id=RUN_ID, target="n4"))
        with pytest.raises(ConflictingUnresolvedWrite):
            journal.begin(_intent(run_id=RUN_ID, target="n4", bindings={"value": "changed"}))
        assert len(journal.list_receipts(RUN_ID)) == 1

        other_target = journal.begin(_intent(run_id=RUN_ID, target="n5"))
        assert other_target.seq == 2

        journal.advance(
            first.id,
            "ISSUING",
            "BLOCKED",
            {"reason": "manual_reconciliation_required"},
        )
        with pytest.raises(ConflictingUnresolvedWrite):
            journal.begin(_intent(run_id=RUN_ID, target="n4"))
        journal.advance(
            first.id,
            "BLOCKED",
            "VERIFIED",
            {"operator_review": True, "evidence_ref": "ev-op", "outcome": "verified"},
        )
        after_resolution = journal.begin(_intent(run_id=RUN_ID, target="n4"))
        assert after_resolution.seq == 3
        assert journal.list_receipts(RUN_ID)[0].state is ActionState.VERIFIED
    finally:
        journal.close()


def test_evidence_and_event_whitelist_reject_raw_and_secret_fields(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        receipt = journal.begin(_intent(action_id=ACTION_ID))
        journal.advance(receipt.id, "PREPARED", "ISSUING")

        bad_evidence: tuple[Mapping[str, Any], ...] = (
            {"raw": "hello"},
            {"evidence_ref": "ev-1", "note": CANARY},
            {"evidence_ref": CANARY},
            {"evidence_ref": "sk-ant-api03-secret"},
            {"evidence_ref": "https://example.com/x"},
            {"evidence_ref": "../escape"},
            {"reason": "raw prompt text"},
            {"code": "NOT_A_CODE"},
            {"effect": "maybe"},
            {"outcome": "raw"},
            {"read_back": "yes"},
            {"evidence_ref": "ev-1", "check_ref": "ev-2"},
        )
        for evidence in bad_evidence:
            with pytest.raises(InvalidEvidenceError):
                journal.advance(receipt.id, "ISSUING", "ACK", evidence)
            assert journal.get_receipt(receipt.id).state is ActionState.ISSUING

        journal.advance(receipt.id, "ISSUING", "ACK", {"code": "OK", "effect": "confirmed"})
        journal.advance(
            receipt.id,
            "ACK",
            "VERIFIED",
            {"read_back": True, "evidence_ref": "ev-ok", "outcome": "verified"},
        )

        before = len(journal.events(RUN_ID))
        valid = journal.emit(
            "capture",
            {"stage": "capture", "duration_ns": 5, "count": 1},
            run_id=RUN_ID,
        )
        assert valid.kind == "capture"
        assert len(journal.events(RUN_ID)) == before + 1
        count_after_valid = len(journal.events(RUN_ID))

        bad_events: tuple[tuple[str, Mapping[str, Any]], ...] = (
            ("raw_event", {"count": 1}),
            ("capture", {"prompt": "hello"}),
            ("capture", {"read_back": "true"}),
            ("capture", {"count": -1}),
            ("capture", {"count": True}),
            ("capture", {"stage": "raw"}),
            ("capture", {"target_ref": "../escape"}),
            ("capture", {"target_ref": "sk-ant-secret"}),
            ("capture", {"target_ref": "raw content"}),
            ("capture", {"target_ref": CANARY}),
        )
        for kind, fields in bad_events:
            with pytest.raises(EventValidationError):
                journal.emit(kind, fields, run_id=RUN_ID)
            assert len(journal.events(RUN_ID)) == count_after_valid
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 3. Concurrency and durability
# ---------------------------------------------------------------------------


def test_concurrent_subprocess_advance_has_single_winner(tmp_path: Path) -> None:
    data_dir = tmp_path / "state"
    journal = _journal(data_dir)
    receipt = journal.begin(_intent(action_id=ACTION_ID, run_id=RUN_ID, target="n4"))
    journal.close()

    worker = textwrap.dedent(
        """\
        import json
        import sys
        import time
        from pathlib import Path

        from deskagent.state import FakeKeychain, Journal

        (
            data_dir,
            receipt_id,
            open_file,
            opened_file,
            go_file,
            result_file,
        ) = sys.argv[1:7]
        deadline = time.monotonic() + 20.0
        while not Path(open_file).exists():
            if time.monotonic() > deadline:
                raise SystemExit("open timeout")
            time.sleep(0.005)
        journal = Journal(data_dir=data_dir, keychain=FakeKeychain())
        Path(opened_file).write_text("opened", encoding="utf-8")
        while not Path(go_file).exists():
            if time.monotonic() > deadline:
                raise SystemExit("go timeout")
            time.sleep(0.005)
        try:
            updated = journal.advance(receipt_id, "PREPARED", "ISSUING")
            result = {"ok": True, "state": updated.state.value}
        except Exception as exc:
            result = {
                "ok": False,
                "error": type(exc).__name__,
                "message": str(exc),
            }
        Path(result_file).write_text(json.dumps(result), encoding="utf-8")
        journal.close()
        """
    )
    worker_count = 4
    procs: list[subprocess.Popen[str]] = []
    result_paths: list[Path] = []
    try:
        for index in range(worker_count):
            open_file = tmp_path / f"open-{index}"
            opened_file = tmp_path / f"opened-{index}"
            result_file = tmp_path / f"result-{index}.json"
            result_paths.append(result_file)
            procs.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        worker,
                        str(data_dir),
                        receipt.id,
                        str(open_file),
                        str(opened_file),
                        str(tmp_path / "go"),
                        str(result_file),
                    ],
                    env=_child_env(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
            )
            open_file.write_text("open", encoding="utf-8")
            deadline = time.monotonic() + 15.0
            while not opened_file.exists():
                proc = procs[-1]
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=5)
                    pytest.fail(
                        f"worker failed to open journal: rc={proc.returncode} "
                        f"stdout={out!r} stderr={err!r}"
                    )
                if time.monotonic() >= deadline:
                    pytest.fail("worker did not open journal in time")
                time.sleep(0.01)

        (tmp_path / "go").write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 20.0
        while not all(path.exists() for path in result_paths):
            for proc, path in zip(procs, result_paths, strict=True):
                # A worker that is done may exit while another still writes its result.
                if proc.poll() is not None and not path.exists():
                    out, err = proc.communicate(timeout=5)
                    pytest.fail(
                        f"worker exited without result: rc={proc.returncode} "
                        f"stdout={out!r} stderr={err!r}"
                    )
            if time.monotonic() >= deadline:
                for proc in procs:
                    if proc.poll() is None:
                        proc.kill()
                pytest.fail("concurrent workers did not finish in time")
            time.sleep(0.01)
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)

    results: list[dict[str, Any]] = []
    for path in result_paths:
        raw = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(raw, dict)
        results.append(raw)
    winners = [result for result in results if result["ok"]]
    losers = [result for result in results if not result["ok"]]
    assert len(winners) == 1
    assert len(losers) == worker_count - 1
    for loser in losers:
        assert loser["error"] in {"StateConflictError", "JournalBusyError"}

    reopened = _journal(data_dir)
    try:
        assert reopened.get_receipt(receipt.id).state is ActionState.ISSUING
        transitions = [
            event for event in reopened.events(RUN_ID) if event.kind == "action_transition"
        ]
        assert len(transitions) == 1
        assert transitions[0].fields["from_state"] == "PREPARED"
        assert transitions[0].fields["to_state"] == "ISSUING"
    finally:
        reopened.close()


def test_disk_full_failure_during_advance_rolls_back_and_stays_prepared(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        receipt = journal.begin(_intent(action_id=ACTION_ID, run_id=RUN_ID, target="n4"))
        with journal.db.read_snapshot() as conn:
            row = conn.execute("PRAGMA page_count").fetchone()
            assert row is not None
            page_count = int(row[0])
            limit = conn.execute(f"PRAGMA max_page_count = {page_count}").fetchone()
            assert limit is not None

        # Consume the remaining free page space in the events table itself so
        # persisting the transition event must allocate a page and fails with
        # SQLite's real disk-full error after the action UPDATE has run.
        seq = 1
        inserted = 0
        for size in (3000, 1500, 800, 400, 200, 100, 50, 25, 12, 6, 3, 1):
            while True:
                try:
                    with journal.db.write_transaction() as conn:
                        conn.execute(
                            "INSERT INTO events(run_id, seq, kind, offset_ns, fields_json) "
                            "VALUES (?, ?, 'stage', 0, ?)",
                            (RUN_ID, seq, json.dumps({"padding": "x" * size})),
                        )
                except DiskFullError:
                    break
                seq += 1
                inserted += 1
                assert inserted < 10_000
        assert inserted >= 1

        with journal.db.read_snapshot() as conn:
            count_before_row = conn.execute("SELECT COUNT(*) FROM events").fetchone()
            assert count_before_row is not None
            events_before = int(count_before_row[0])

        dispatched = False
        with pytest.raises((DiskFullError, StorageError)):
            journal.advance(receipt.id, "PREPARED", "ISSUING")
            dispatched = True
        assert dispatched is False
        assert journal.get_receipt(receipt.id).state is ActionState.PREPARED
        with journal.db.read_snapshot() as conn:
            count_after_row = conn.execute("SELECT COUNT(*) FROM events").fetchone()
            assert count_after_row is not None
            assert int(count_after_row[0]) == events_before
    finally:
        journal.close()

    reopened = _journal(tmp_path / "state")
    try:
        assert reopened.get_receipt(ACTION_ID).state is ActionState.PREPARED
        assert all(event.kind != "action_transition" for event in reopened.events(RUN_ID))
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# 4. Request digests, key availability, secret privacy and process defaults
# ---------------------------------------------------------------------------


def test_keyed_request_digest_stable_across_journals_for_equivalent_material(
    tmp_path: Path,
) -> None:
    keychain = FakeKeychain()
    journal_a = _journal(tmp_path / "state-a", keychain=keychain)
    try:
        intent_a = _intent(
            action_id=new_uuid4(),
            run_id=RUN_ID,
            scope_id=SCOPE_ID,
            target="n4",
            bindings={"value": "hello", "count": 3},
            revision=4,
            epoch=2,
            deadline_ns=999,
        )
        receipt_a = journal_a.begin(intent_a)
        assert journal_a.key_available is True
        assert journal_a.cross_run_comparison is True
        key = keychain.snapshot().get(JOURNAL_DIGEST_KEY_NAME)
        assert key is not None and len(key) >= 8
        assert receipt_a.request_digest is not None
        assert len(receipt_a.request_digest) == 64

        from deskagent.state import intent_canonical_bytes, request_digest_for

        intent_b = _intent(
            action_id=new_uuid4(),
            run_id=RUN_ID_2,
            scope_id=SCOPE_ID,
            target="n4",
            bindings={"value": "hello", "count": 3},
            revision=4,
            epoch=7,
            deadline_ns=123_456,
        )
        assert intent_canonical_bytes(intent_a) == intent_canonical_bytes(intent_b)
        assert request_digest_for(intent_a, key) == receipt_a.request_digest
        digest_a = receipt_a.request_digest
    finally:
        journal_a.close()

    reopened = _journal(tmp_path / "state-a", keychain=keychain)
    try:
        assert reopened.key_available is True
        assert reopened.cross_run_comparison is True
        assert reopened.get_receipt(receipt_a.id).request_digest == digest_a
    finally:
        reopened.close()

    journal_b = _journal(tmp_path / "state-b", keychain=keychain)
    try:
        receipt_b = journal_b.begin(intent_b)
        assert receipt_b.request_digest == digest_a
        receipt_c = journal_b.begin(
            _intent(
                action_id=new_uuid4(),
                run_id=RUN_ID_3,
                scope_id=SCOPE_ID,
                target="n4",
                bindings={"value": "different", "count": 3},
                revision=4,
            )
        )
        assert receipt_c.request_digest is not None
        assert receipt_c.request_digest != digest_a
    finally:
        journal_b.close()


@pytest.mark.parametrize(
    "keychain",
    [
        FakeKeychain(readonly=True),
        FakeKeychain(fail_get=True),
        FakeKeychain(fail_set=True),
    ],
)
def test_missing_or_readonly_key_leaves_digest_null_and_disables_comparison(
    tmp_path: Path, keychain: FakeKeychain
) -> None:
    journal = _journal(tmp_path / "state", keychain=keychain)
    try:
        assert journal.key_available is False
        assert journal.cross_run_comparison is False
        receipt = journal.begin(_intent(action_id=ACTION_ID, run_id=RUN_ID, target="n4"))
        assert receipt.request_digest is None
        with journal.db.read_snapshot() as conn:
            row = conn.execute(
                "SELECT request_digest FROM actions WHERE id = ?", (receipt.id,)
            ).fetchone()
            assert row is not None and row[0] is None
        assert keychain.snapshot() == {}
        journal.advance(receipt.id, "PREPARED", "ISSUING")
        with pytest.raises(ConflictingUnresolvedWrite):
            journal.begin(
                _intent(
                    action_id=new_uuid4(),
                    run_id=RUN_ID,
                    target="n4",
                    bindings={"value": "other"},
                )
            )
    finally:
        journal.close()


def test_raw_secret_canary_never_reaches_db_wal_shm_or_export(tmp_path: Path) -> None:
    keychain = FakeKeychain()
    journal = _journal(tmp_path / "state", keychain=keychain)
    try:
        intent = _intent(
            action_id=ACTION_ID,
            run_id=RUN_ID,
            target="n4",
            bindings={"value": CANARY, "token": CANARY},
        )
        receipt = journal.begin(intent)
        assert receipt.request_digest is not None
        assert CANARY not in journal.get_receipt(receipt.id).to_dict().values()

        with pytest.raises(InvalidEvidenceError):
            journal.advance(receipt.id, "PREPARED", "ISSUING", {"raw": CANARY})
        journal.advance(receipt.id, "PREPARED", "ISSUING")
        with pytest.raises(InvalidEvidenceError):
            journal.advance(
                receipt.id,
                "ISSUING",
                "ACK",
                {"evidence_ref": CANARY},
            )
        with pytest.raises(InvalidEvidenceError):
            journal.advance(
                receipt.id,
                "ISSUING",
                "ACK",
                {"outcome": CANARY},
            )
        assert journal.get_receipt(receipt.id).state is ActionState.ISSUING
        journal.advance(receipt.id, "ISSUING", "ACK", {"code": "OK", "effect": "confirmed"})
        journal.advance(
            receipt.id,
            "ACK",
            "VERIFIED",
            {"read_back": True, "evidence_ref": "ev-safe", "outcome": "verified"},
        )
        with pytest.raises(EventValidationError):
            journal.emit("capture", {"target_ref": CANARY}, run_id=RUN_ID)
        with pytest.raises(EventValidationError):
            journal.emit("capture", {"raw": CANARY}, run_id=RUN_ID)
        journal.emit(
            "capture",
            {"stage": "capture", "duration_ns": 7, "target_ref": "n4"},
            run_id=RUN_ID,
        )

        exported = json.dumps(
            journal.export_aggregates(SCOPE_ID), sort_keys=True, ensure_ascii=False
        )
        assert CANARY not in exported
        assert ACTION_ID not in exported
        assert RUN_ID not in exported

        wal_path = Path(f"{journal.db_path}-wal")
        shm_path = Path(f"{journal.db_path}-shm")
        assert wal_path.exists()
        assert shm_path.exists()
        key = keychain.snapshot()[JOURNAL_DIGEST_KEY_NAME]
        canary_bytes = CANARY.encode("utf-8")
        files = [path for path in journal.data_dir.rglob("*") if path.is_file()]
        assert any(path == journal.db_path for path in files)
        assert any(path == wal_path for path in files)
        assert any(path == shm_path for path in files)
        for path in files:
            data = path.read_bytes()
            assert canary_bytes not in data, path.name
            assert key not in data, path.name
    finally:
        journal.close()

    # Closed database remains free of raw material.
    for path in (tmp_path / "state").rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            assert CANARY.encode("utf-8") not in data
            key = keychain.snapshot()[JOURNAL_DIGEST_KEY_NAME]
            assert key not in data


def test_sdk_debug_logging_and_core_dump_privacy_defaults(tmp_path: Path) -> None:
    logger_names = ("anthropic", "anthropic._client", "httpx", "urllib3")
    saved_levels = {name: logging.getLogger(name).level for name in logger_names}
    try:
        for name in logger_names:
            logging.getLogger(name).setLevel(logging.DEBUG)
        journal = _journal(tmp_path / "state")
        try:
            assert journal.core_dumps_disabled is True
            for name in logger_names:
                assert logging.getLogger(name).level == logging.WARNING
        finally:
            journal.close()
    finally:
        for name, level in saved_levels.items():
            logging.getLogger(name).setLevel(level)

    # Verify the public helper is idempotent and disables debug on SDK loggers.
    logging.getLogger("anthropic").setLevel(logging.DEBUG)
    disable_sdk_debug_logging()
    assert logging.getLogger("anthropic").level == logging.WARNING

    if os.name == "posix":
        worker = textwrap.dedent(
            """\
            import json
            import resource
            from deskagent.state import disable_core_dumps

            disabled = disable_core_dumps()
            soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
            print(json.dumps({"disabled": disabled, "limits": [soft, hard]}))
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", worker],
            env=_child_env(),
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["disabled"] is True
        assert payload["limits"] == [0, 0]
    else:
        assert isinstance(disable_core_dumps(), bool)


# ---------------------------------------------------------------------------
# 5. Billing, usage, reservations and budget caps
# ---------------------------------------------------------------------------


def test_exact_decimal_billing_disjoint_counters_and_long_context_boundary() -> None:
    breakdown = compute_cost(fresh=1_000, cache_write_5m=0, cache_read=2_000, output=120)
    assert breakdown.total_prompt_tokens == 3_000
    assert breakdown.multiplier == 1
    assert breakdown.invariant_failure is False
    assert breakdown.rate_rev == RATE_REV
    assert breakdown.cost_micro_usd == 180

    mixed = compute_cost(fresh=1_000, cache_write_5m=500, cache_read=2_000, output=120)
    assert mixed.total_prompt_tokens == 3_500
    # 100 + 62.5 + 20 + 60 = 242.5 microdollars, once rounded half up.
    assert mixed.cost_micro_usd == 243

    at_threshold = compute_cost(fresh=100_000, cache_write_5m=0, cache_read=0, output=0)
    assert at_threshold.total_prompt_tokens == 100_000
    assert at_threshold.multiplier == 1
    assert at_threshold.invariant_failure is False
    assert at_threshold.rate_rev == RATE_REV
    assert at_threshold.cost_micro_usd == 10_000

    above_threshold = compute_cost(fresh=100_001, cache_write_5m=0, cache_read=0, output=0)
    assert above_threshold.total_prompt_tokens == 100_001
    assert above_threshold.multiplier == 5
    assert above_threshold.invariant_failure is True
    assert above_threshold.rate_rev == LONG_CONTEXT_RATE_REV
    assert above_threshold.cost_micro_usd == 50_001

    low_rates, low_mult, low_flag = rates_for_prompt(100_000)
    high_rates, high_mult, high_flag = rates_for_prompt(100_001)
    assert low_mult == 1 and low_flag is False
    assert high_mult == 5 and high_flag is True
    for name in ("fresh", "cache_write_5m", "cache_read", "output"):
        assert high_rates[name] == low_rates[name] * 5

    # Cache-hit tokens count toward the shared prompt threshold and are not
    # added on top of fresh input a second time.
    shared_boundary = compute_cost(fresh=50_000, cache_write_5m=0, cache_read=50_001, output=0)
    assert shared_boundary.total_prompt_tokens == 100_001
    assert shared_boundary.multiplier == 5
    assert shared_boundary.invariant_failure is True


def test_long_context_usage_emits_invariant_failure_event(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        record = journal.record_usage(
            {
                "run_id": RUN_ID,
                "request_id": "req-long-context",
                "model": "claude-haiku-5-5",
                "effort": "low",
                "fresh": 100_001,
                "cache_write_5m": 0,
                "cache_read": 0,
                "output": 0,
            }
        )
        assert record.invariant_failure is True
        assert record.rate_rev == LONG_CONTEXT_RATE_REV
        assert record.cost_micro_usd == 50_001
        assert journal.get_usage("req-long-context") == record
        events = journal.events(RUN_ID)
        usage_events = [event for event in events if event.kind == "usage_recorded"]
        assert len(usage_events) == 1
        assert usage_events[0].fields["invariant_failure"] is True
        assert usage_events[0].fields["cost_micro_usd"] == 50_001
        failure_events = [event for event in events if event.kind == "invariant_failure"]
        assert len(failure_events) == 1
        assert failure_events[0].fields["reason"] == "long_context_multiplier"
        assert failure_events[0].fields["invariant_failure"] is True
        assert failure_events[0].fields["rate_rev"] == LONG_CONTEXT_RATE_REV
    finally:
        journal.close()


def test_usage_duplicate_idempotency_conflict_and_cost_validation(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        usage: dict[str, Any] = {
            "run_id": RUN_ID,
            "request_id": "req-exact-1",
            "model": "claude-haiku-5-5",
            "effort": "low",
            "fresh": 1_000,
            "cache_write_5m": 0,
            "cache_read": 2_000,
            "output": 120,
            "estimated": False,
        }
        first = journal.record_usage(usage)
        assert first.cost_micro_usd == 180
        assert first.estimated is False
        assert first.fresh == 1_000
        assert first.cache_read == 2_000
        assert first.output == 120
        retry = journal.record_usage(dict(usage))
        assert retry == first
        assert len(journal.list_usage(RUN_ID)) == 1
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.confirmed_micro_usd == 180
        assert snapshot.estimated_micro_usd == 0
        assert snapshot.requests_used == 1
        assert snapshot.remaining_micro_usd == DEFAULT_TASK_CAP_MICRO_USD - 180

        with pytest.raises(UsageConflictError):
            journal.record_usage({**usage, "output": 121})
        with pytest.raises(UsageConflictError):
            journal.record_usage({**usage, "model": "claude-haiku-5-6"})
        assert len(journal.list_usage(RUN_ID)) == 1
        assert journal.get_usage("req-exact-1") == first
        assert journal.budget.snapshot(RUN_ID) == snapshot

        with pytest.raises(UsageValidationError):
            journal.record_usage(
                {
                    **usage,
                    "request_id": "req-bad-cost",
                    "cost_micro_usd": 181,
                }
            )
        assert journal.get_usage("req-bad-cost") is None

        with pytest.raises(UsageValidationError):
            journal.record_usage(
                {**usage, "request_id": "req-unknown-est", "fresh": None, "estimated": False}
            )
        assert journal.get_usage("req-unknown-est") is None

        usage_events = [event for event in journal.events(RUN_ID) if event.kind == "usage_recorded"]
        assert len(usage_events) == 1
    finally:
        journal.close()


def test_estimated_unknown_usage_consumes_budget_until_reconciled(tmp_path: Path) -> None:
    keychain = FakeKeychain()
    data_dir = tmp_path / "state"
    journal = _journal(data_dir, keychain=keychain)
    try:
        unknown = journal.record_usage(
            {
                "run_id": RUN_ID,
                "scope_id": SCOPE_ID,
                "request_id": "req-unknown",
                "model": "claude-haiku-5-5",
                "effort": "low",
            }
        )
        assert unknown.estimated is True
        assert unknown.cost_micro_usd == DEFAULT_TASK_CAP_MICRO_USD
        assert unknown.fresh is None and unknown.cache_read is None
        assert unknown.rate_rev == RATE_REV
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.confirmed_micro_usd == 0
        assert snapshot.estimated_micro_usd == DEFAULT_TASK_CAP_MICRO_USD
        assert snapshot.spent_micro_usd == DEFAULT_TASK_CAP_MICRO_USD
        assert snapshot.remaining_micro_usd == 0
        assert snapshot.requests_used == 1
        with pytest.raises(BudgetExceeded):
            journal.reserve(RUN_ID, 1)

        exported = journal.export_aggregates(SCOPE_ID)
        assert exported["usage"]["estimated_count"] == 1
        assert exported["usage"]["estimated_cost_micro_usd"] == DEFAULT_TASK_CAP_MICRO_USD
        assert exported["usage"]["confirmed_count"] == 0
        assert exported["usage"]["confirmed_cost_micro_usd"] == 0
        assert exported["usage"]["total_cost_micro_usd"] == DEFAULT_TASK_CAP_MICRO_USD
    finally:
        journal.close()

    reopened = _journal(data_dir, keychain=keychain)
    try:
        restored = reopened.budget.snapshot(RUN_ID)
        assert restored.confirmed_micro_usd == 0
        assert restored.estimated_micro_usd == DEFAULT_TASK_CAP_MICRO_USD
        assert restored.remaining_micro_usd == 0
        assert restored.requests_used == 1

        reconciled = reopened.reconcile_usage(
            "req-unknown",
            {"fresh": 1_000, "cache_write_5m": 0, "cache_read": 2_000, "output": 120},
        )
        assert reconciled.estimated is False
        assert reconciled.cost_micro_usd == 180
        assert reconciled.fresh == 1_000
        assert reconciled.cache_read == 2_000
        assert reconciled.output == 120
        assert reopened.get_usage("req-unknown") == reconciled
        snapshot = reopened.budget.snapshot(RUN_ID)
        assert snapshot.estimated_micro_usd == 0
        assert snapshot.confirmed_micro_usd == 180
        assert snapshot.remaining_micro_usd == DEFAULT_TASK_CAP_MICRO_USD - 180
        assert snapshot.requests_used == 1

        reservation = reopened.reserve(RUN_ID, 1)
        assert reopened.budget.snapshot(RUN_ID).reserved_micro_usd == 1
        assert reopened.budget.release(reservation) is True
        assert reopened.budget.snapshot(RUN_ID).reserved_micro_usd == 0

        with pytest.raises(UsageConflictError):
            reopened.reconcile_usage(
                "req-unknown",
                {"fresh": 1, "cache_write_5m": 0, "cache_read": 0, "output": 0},
            )
        assert reopened.get_usage("req-unknown") == reconciled

        bounded = reopened.record_usage(
            {
                "run_id": RUN_ID,
                "scope_id": SCOPE_ID,
                "request_id": "req-estimated-bound",
                "model": "claude-haiku-5-5",
                "effort": "low",
                "upper_bound_micro_usd": 5_000,
            }
        )
        assert bounded.estimated is True
        assert bounded.cost_micro_usd == 5_000
        bounded_snapshot = reopened.budget.snapshot(RUN_ID)
        assert bounded_snapshot.confirmed_micro_usd == 180
        assert bounded_snapshot.estimated_micro_usd == 5_000
        assert bounded_snapshot.remaining_micro_usd == DEFAULT_TASK_CAP_MICRO_USD - 180 - 5_000
        bounded_export = reopened.export_aggregates(SCOPE_ID)
        assert bounded_export["usage"]["estimated_count"] == 1
        assert bounded_export["usage"]["estimated_cost_micro_usd"] == 5_000
        assert bounded_export["usage"]["confirmed_count"] == 1
        assert bounded_export["usage"]["confirmed_cost_micro_usd"] == 180
    finally:
        reopened.close()


def test_failed_retry_and_interrupted_calls_are_recorded(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state")
    try:
        failed = journal.record_usage(
            {
                "run_id": RUN_ID,
                "request_id": "req-failed",
                "model": "claude-haiku-5-5",
                "effort": "low",
                "fresh": 0,
                "cache_write_5m": 0,
                "cache_read": 0,
                "output": 0,
            }
        )
        assert failed.cost_micro_usd == 0
        assert failed.estimated is False

        retry = journal.record_usage(
            {
                "run_id": RUN_ID,
                "request_id": "req-retry",
                "model": "claude-haiku-5-5",
                "effort": "low",
                "fresh": 1_000,
                "cache_write_5m": 0,
                "cache_read": 2_000,
                "output": 120,
            }
        )
        assert retry.cost_micro_usd == 180

        interrupted = journal.record_usage(
            {
                "run_id": RUN_ID,
                "request_id": "req-interrupted",
                "model": "claude-haiku-5-5",
                "effort": "low",
                "upper_bound_micro_usd": 7_000,
            }
        )
        assert interrupted.estimated is True
        assert interrupted.cost_micro_usd == 7_000

        rows = journal.list_usage(RUN_ID)
        assert [row.request_id for row in rows] == [
            "req-failed",
            "req-retry",
            "req-interrupted",
        ]
        assert [row.cost_micro_usd for row in rows] == [0, 180, 7_000]
        assert [row.estimated for row in rows] == [False, False, True]
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.confirmed_micro_usd == 180
        assert snapshot.estimated_micro_usd == 7_000
        assert snapshot.requests_used == 3
    finally:
        journal.close()


def test_default_caps_reservation_refusal_and_settlement(tmp_path: Path) -> None:
    assert DEFAULT_TASK_CAP_MICRO_USD == 250_000
    assert DEFAULT_MAX_PROVIDER_REQUESTS == 60
    assert DEFAULT_MAX_PRIMITIVES == 150
    assert DEFAULT_MAX_ACTIVE_NS == 180_000_000_000
    assert BudgetCaps() == BudgetCaps(
        max_cost_micro_usd=250_000,
        max_requests=60,
        max_primitives=150,
        max_active_ns=180_000_000_000,
    )

    journal = _journal(tmp_path / "state")
    try:
        assert journal.budget.caps == BudgetCaps()
        snapshot_zero = journal.budget.snapshot(RUN_ID)
        for over_bound, kwargs in (
            (250_001, {}),
            (1, {"requests": 61}),
            (1, {"primitives": 151}),
            (1, {"active_ns": 180_000_000_001}),
        ):
            with pytest.raises(BudgetExceeded):
                journal.reserve(RUN_ID, over_bound, **kwargs)
            assert journal.budget.snapshot(RUN_ID) == snapshot_zero

        full = journal.reserve(
            RUN_ID,
            UpperBound(
                cost_micro_usd=250_000,
                requests=60,
                primitives=150,
                active_ns=180_000_000_000,
            ),
        )
        full_snapshot = journal.budget.snapshot(RUN_ID)
        assert full_snapshot.reserved_micro_usd == 250_000
        assert full_snapshot.requests_reserved == 60
        assert full_snapshot.primitives_reserved == 150
        assert full_snapshot.active_ns_reserved == 180_000_000_000
        assert full_snapshot.remaining_micro_usd == 0
        assert full_snapshot.requests_remaining == 0
        assert full_snapshot.primitives_remaining == 0
        assert full_snapshot.active_ns_remaining == 0
        with pytest.raises(BudgetExceeded):
            journal.reserve(RUN_ID, 1)
        with pytest.raises(BudgetExceeded):
            journal.reserve(RUN_ID, 0, requests=1)
        assert journal.budget.release(full) is True
        assert journal.budget.release(full) is False
        assert journal.budget.snapshot(RUN_ID) == snapshot_zero

        partial = journal.reserve(RUN_ID, 200_000)
        with pytest.raises(BudgetExceeded):
            journal.reserve(RUN_ID, 50_001)
        journal.reserve(RUN_ID, 50_000)
        assert journal.budget.snapshot(RUN_ID).reserved_micro_usd == 250_000
        assert journal.budget.release(partial) is True
        assert journal.budget.snapshot(RUN_ID).reserved_micro_usd == 50_000

        settled_journal = _journal(tmp_path / "settled-state")
        try:
            reservation = settled_journal.reserve(
                RUN_ID,
                5_000,
                request_id="req-settle",
                requests=1,
                primitives=2,
                active_ns=1_000,
            )
            reserved_snapshot = settled_journal.budget.snapshot(RUN_ID)
            assert reserved_snapshot.reserved_micro_usd == 5_000
            assert reserved_snapshot.requests_reserved == 1
            assert reserved_snapshot.primitives_reserved == 2
            assert reserved_snapshot.active_ns_reserved == 1_000
            assert reserved_snapshot.remaining_micro_usd == 245_000

            usage = settled_journal.record_usage(
                {
                    "run_id": RUN_ID,
                    "request_id": "req-settle",
                    "model": "claude-haiku-5-5",
                    "effort": "low",
                    "fresh": 1_000,
                    "cache_write_5m": 0,
                    "cache_read": 2_000,
                    "output": 120,
                }
            )
            assert usage.cost_micro_usd == 180
            settled = settled_journal.budget.snapshot(RUN_ID)
            assert settled.reserved_micro_usd == 0
            assert settled.requests_reserved == 0
            assert settled.primitives_reserved == 0
            assert settled.active_ns_reserved == 0
            assert settled.confirmed_micro_usd == 180
            assert settled.requests_used == 1
            assert settled.remaining_micro_usd == 249_820
            assert settled_journal.budget.release(reservation) is False

            tracker = BudgetTracker()
            tracker_record, _ = normalize_usage(
                {
                    "run_id": RUN_ID,
                    "request_id": "req-tracker",
                    "model": "claude-haiku-5-5",
                    "effort": "low",
                    "fresh": 1_000,
                    "cache_write_5m": 0,
                    "cache_read": 2_000,
                    "output": 120,
                },
                remaining_micro_usd=250_000,
            )
            tracker_snapshot = tracker.record_activity(RUN_ID, primitives=2, active_ns=10)
            assert tracker_snapshot.primitives_used == 2
            with pytest.raises(BudgetError):
                tracker.reserve(RUN_ID, 250_001)
            tracker.commit_usage(
                RUN_ID,
                tracker_record.request_id,
                tracker_record.cost_micro_usd,
            )
            assert tracker.snapshot(RUN_ID).confirmed_micro_usd == 180
        finally:
            settled_journal.close()
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 6. Metrics and UTC time behavior
# ---------------------------------------------------------------------------


def test_independent_monotonic_stage_timings_and_provider_timing(tmp_path: Path) -> None:
    clock = _StepClock(1_000)
    journal = _journal(tmp_path / "state", mono_ns=clock.now_ns)
    try:
        journal.begin(_intent(run_id=RUN_ID, scope_id=SCOPE_ID))
        recorder = TimingRecorder(mono_ns=clock.now_ns, journal=journal, run_id=RUN_ID)
        durations = {
            Stage.CAPTURE: 10,
            Stage.ENCODE: 20,
            Stage.QUEUE: 30,
            Stage.PROVIDER_START: 40,
            Stage.PROVIDER_FIRST_BYTE: 50,
            Stage.PROVIDER_COMPLETE_PROPOSAL: 60,
            Stage.PROVIDER_PLAN_READY: 70,
            Stage.GUARD: 80,
            Stage.DISPATCH: 90,
            Stage.SETTLE: 100,
            Stage.VERIFY: 110,
        }
        for expected_sequence, (stage, delta) in enumerate(durations.items(), start=1):
            with recorder.measure(stage) as timing:
                clock.advance(delta)
            assert timing.stage is stage
            assert timing.duration_ns == delta
            assert timing.ended_ns - timing.started_ns == delta
            assert timing.sequence == expected_sequence

        timings = recorder.timings()
        assert [item.stage for item in timings] == list(durations)
        assert [item.sequence for item in timings] == list(range(1, len(durations) + 1))
        assert [item.duration_ns for item in timings] == list(durations.values())
        grouped = recorder.by_stage()
        for stage, delta in durations.items():
            assert grouped[stage][0].duration_ns == delta
            assert recorder.total_ns(stage) == delta
            assert recorder.latest(stage) == grouped[stage][-1]

        stage_events = [
            event
            for event in journal.events(RUN_ID)
            if event.kind in {stage.value for stage in Stage}
        ]
        assert [event.kind for event in stage_events] == [stage.value for stage in durations]
        for event in stage_events:
            assert event.fields["stage"] == event.kind
            assert event.fields["duration_ns"] == durations[Stage(event.kind)]
            assert event.fields["start_ns"] >= 1_000

        action_id = new_uuid4()
        explicit = recorder.record(
            Stage.GUARD,
            started_ns=clock.now_ns(),
            ended_ns=clock.now_ns() + 5,
            action_id=action_id,
        )
        assert explicit.duration_ns == 5
        assert explicit.sequence == len(durations) + 1
        assert explicit.action_id == action_id
        last_event = journal.events(RUN_ID)[-1]
        assert last_event.kind == Stage.GUARD.value
        assert last_event.fields["action_id"] == action_id
        assert last_event.fields["duration_ns"] == 5

        provider = ProviderTiming(
            start_ns=1_000,
            first_byte_ns=1_500,
            complete_proposal_ns=5_000,
            executable_plan_ns=8_000,
        )
        assert provider.client_ttft_ns == 500
        assert provider.proposal_complete_elapsed_ns == 4_000
        assert provider.time_to_executable_plan_ns == 7_000
        assert provider.plan_build_ns == 3_000
        assert provider.time_to_executable_plan_ns > provider.client_ttft_ns
        assert (
            ProviderTiming.from_marks(
                start_ns=1_000,
                first_byte_ns=1_500,
                complete_proposal_ns=5_000,
                executable_plan_ns=8_000,
            )
            == provider
        )
        for bad_marks in (
            {"start_ns": 10, "first_byte_ns": 9},
            {"start_ns": 10, "first_byte_ns": 20, "complete_proposal_ns": 19},
            {
                "start_ns": 10,
                "first_byte_ns": 20,
                "complete_proposal_ns": 30,
                "executable_plan_ns": 29,
            },
            {"start_ns": -1},
            {"start_ns": 10, "executable_plan_ns": 5},
        ):
            with pytest.raises(MetricsError):
                ProviderTiming(**bad_marks)
    finally:
        journal.close()


def test_backwards_wall_clock_preserves_order_and_monotonic_timing(tmp_path: Path) -> None:
    wall = _WallClock(datetime(2026, 5, 10, 12, 0, 0, tzinfo=UTC))
    mono = _StepClock(5_000)
    journal = _journal(tmp_path / "state", utc_now=wall.now, mono_ns=mono.now_ns)
    try:
        first = journal.begin(_intent(action_id=new_uuid4(), run_id=RUN_ID, target="n4"))
        mono.advance(10)
        journal.advance(first.id, "PREPARED", "ISSUING")
        mono.advance(10)
        second = journal.begin(_intent(action_id=new_uuid4(), run_id=RUN_ID, target="n5"))
        mono.advance(10)
        journal.advance(second.id, "PREPARED", "ISSUING")

        wall.current = datetime(2026, 5, 9, 0, 0, 0, tzinfo=UTC)
        third = journal.begin(_intent(action_id=new_uuid4(), run_id=RUN_ID_2, target="n4"))
        mono.advance(10)
        journal.advance(third.id, "PREPARED", "ISSUING")

        wall.current = datetime(2026, 5, 11, 0, 0, 0, tzinfo=UTC)
        fourth = journal.begin(_intent(action_id=new_uuid4(), run_id=RUN_ID_3, target="n4"))
        mono.advance(10)
        journal.advance(fourth.id, "PREPARED", "ISSUING")

        with journal.db.read_snapshot() as conn:
            rows = conn.execute("SELECT id, started_utc FROM runs ORDER BY rowid").fetchall()
        assert len(rows) == 3
        starts = {str(row["id"]): str(row["started_utc"]) for row in rows}
        assert starts[RUN_ID] == format_rfc3339_utc(datetime(2026, 5, 10, 12, 0, 0, tzinfo=UTC))
        assert starts[RUN_ID_2] == format_rfc3339_utc(datetime(2026, 5, 9, 0, 0, 0, tzinfo=UTC))
        assert starts[RUN_ID_3] == format_rfc3339_utc(datetime(2026, 5, 11, 0, 0, 0, tzinfo=UTC))
        for value in starts.values():
            assert value.endswith("Z")
            assert parse_rfc3339_utc(value).tzinfo is UTC

        assert [item.id for item in journal.list_receipts(RUN_ID)] == [first.id, second.id]
        assert [item.seq for item in journal.list_receipts(RUN_ID)] == [1, 2]
        assert [item.id for item in journal.unresolved(SCOPE_ID)] == [
            first.id,
            second.id,
            third.id,
            fourth.id,
        ]
        events = journal.events(RUN_ID)
        assert [event.seq for event in events] == list(range(1, len(events) + 1))
        offsets = [event.offset_ns for event in events]
        assert offsets == sorted(offsets)
        receipt = journal.get_receipt(first.id)
        assert receipt.started_ns == 5_000
        assert journal.get_receipt(second.id).started_ns > receipt.started_ns

        recorder = TimingRecorder(mono_ns=mono.now_ns, journal=journal, run_id=RUN_ID)
        with recorder.measure(Stage.CAPTURE) as timing:
            mono.advance(17)
        assert timing.duration_ns == 17

        for bad_now in (
            datetime(2026, 5, 12, tzinfo=None),
            datetime(2026, 5, 12, tzinfo=timezone(timedelta(hours=2))),
            "2026-05-12T00:00:00+00:00",
            "not-a-time",
        ):
            with pytest.raises(JournalError):
                journal.purge(SCOPE_ID, now=bad_now, review_unresolved=True)
            with pytest.raises(JournalError):
                journal.export_aggregates(SCOPE_ID, now=bad_now)

        exported = journal.export_aggregates(SCOPE_ID, now="2026-05-12T00:00:00Z")
        assert str(exported["generated_utc"]).endswith("Z")
        assert parse_rfc3339_utc(str(exported["generated_utc"])) == datetime(
            2026, 5, 12, 0, 0, 0, tzinfo=UTC
        )

        bad_clock_root = tmp_path / "bad-clock"
        bad_journal = _journal(
            bad_clock_root,
            utc_now=lambda: datetime(2026, 5, 12, tzinfo=timezone(timedelta(hours=3))),
        )
        try:
            with pytest.raises(JournalError):
                bad_journal.begin(_intent(action_id=new_uuid4()))
            assert bad_journal.list_receipts() == []
        finally:
            bad_journal.close()
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 7. Retention, purge review and sanitized aggregate export
# ---------------------------------------------------------------------------


def test_retention_purge_review_and_scope_isolation(tmp_path: Path) -> None:
    wall = _WallClock(FIXED_UTC)
    journal = _journal(tmp_path / "state", utc_now=wall.now)
    try:
        old = FIXED_UTC - timedelta(days=31)
        wall.current = old
        old_verified_id = _verify_receipt(journal, run_id=RUN_ID, target="n-old-v")
        journal.record_usage(
            {
                "run_id": RUN_ID,
                "request_id": "req-old-usage",
                "model": "claude-haiku-5-5",
                "effort": "low",
                "fresh": 1_000,
                "cache_write_5m": 0,
                "cache_read": 2_000,
                "output": 120,
            }
        )
        old_failed_id = _fail_receipt(journal, run_id=RUN_ID_2, target="n-old-f")

        wall.current = FIXED_UTC - timedelta(days=10)
        mid_id = _verify_receipt(journal, run_id=RUN_ID_3, target="n-mid")
        wall.current = FIXED_UTC - timedelta(days=6)
        recent_id = _verify_receipt(journal, run_id=RUN_ID_4, target="n-recent")

        wall.current = FIXED_UTC - timedelta(days=40)
        old_unresolved = journal.begin(_intent(run_id=new_uuid4(), target="n-unresolved"))
        journal.advance(old_unresolved.id, "PREPARED", "ISSUING")

        wall.current = FIXED_UTC - timedelta(days=31)
        other_scope_run = new_uuid4()
        other_scope_id = _verify_receipt(
            journal,
            run_id=other_scope_run,
            scope_id=OTHER_SCOPE_ID,
            target="n-other",
        )
        wall.current = FIXED_UTC

        with pytest.raises(UnresolvedReviewRequired) as excinfo:
            journal.purge(SCOPE_ID, now=FIXED_UTC)
        assert old_unresolved.id in excinfo.value.receipt_ids
        assert journal.get_receipt(old_verified_id).state is ActionState.VERIFIED
        assert journal.get_receipt(mid_id).state is ActionState.VERIFIED
        assert journal.get_usage("req-old-usage") is not None

        seen_false: list[tuple[str, ...]] = []

        def review_false(items: tuple[Receipt, ...]) -> bool:
            seen_false.append(tuple(item.id for item in items))
            return False

        with pytest.raises(UnresolvedReviewRequired):
            journal.purge(
                SCOPE_ID,
                now=FIXED_UTC,
                review_unresolved=review_false,
            )
        assert seen_false == [(old_unresolved.id,)]
        assert journal.get_receipt(old_verified_id).state is ActionState.VERIFIED

        seen_true: list[tuple[str, ...]] = []

        def review(items: tuple[Receipt, ...]) -> bool:
            seen_true.append(tuple(item.id for item in items))
            return True

        report = journal.purge(
            SCOPE_ID,
            now=FIXED_UTC,
            review_unresolved=review,
        )
        assert seen_true == [(old_unresolved.id,)]
        assert report.scope_id == SCOPE_ID
        assert report.receipts_deleted == 2
        assert report.runs_deleted == 2
        assert report.unresolved_preserved == 1
        assert report.reviewed_unresolved == (old_unresolved.id,)
        assert report.cutoff_utc == format_rfc3339_utc(FIXED_UTC - timedelta(days=30))
        assert report.events_cutoff_utc == format_rfc3339_utc(FIXED_UTC - timedelta(days=7))
        assert parse_rfc3339_utc(report.cutoff_utc).tzinfo is UTC

        with pytest.raises(ReceiptNotFoundError):
            journal.get_receipt(old_verified_id)
        with pytest.raises(ReceiptNotFoundError):
            journal.get_receipt(old_failed_id)
        assert journal.get_usage("req-old-usage") is None

        assert journal.get_receipt(mid_id).state is ActionState.VERIFIED
        assert journal.get_receipt(recent_id).state is ActionState.VERIFIED
        assert journal.events(RUN_ID_3) == []
        assert journal.events(RUN_ID_4) != []
        assert journal.get_receipt(old_unresolved.id).state is ActionState.ISSUING
        assert [item.id for item in journal.unresolved(SCOPE_ID)] == [old_unresolved.id]
        assert journal.get_receipt(other_scope_id).state is ActionState.VERIFIED
        assert journal.events(other_scope_run) != []

        second = journal.purge(SCOPE_ID, now=FIXED_UTC, review_unresolved=True)
        assert second.receipts_deleted == 0
        assert second.events_deleted == 0
        assert second.unresolved_preserved == 1
        assert second.reviewed_unresolved == (old_unresolved.id,)
        assert journal.get_receipt(old_unresolved.id).state is ActionState.ISSUING
    finally:
        journal.close()


def test_export_aggregates_is_local_only_and_sanitized(tmp_path: Path) -> None:
    journal = _journal(tmp_path / "state", utc_now=lambda: FIXED_UTC)
    try:
        verified_id = _verify_receipt(journal, run_id=RUN_ID, target="n4")
        journal.record_usage(
            {
                "run_id": RUN_ID,
                "scope_id": SCOPE_ID,
                "request_id": "req-export-exact",
                "model": "claude-haiku-5-5",
                "effort": "low",
                "fresh": 1_000,
                "cache_write_5m": 0,
                "cache_read": 2_000,
                "output": 120,
            }
        )
        journal.emit(
            "capture",
            {"stage": "capture", "duration_ns": 42, "count": 1},
            run_id=RUN_ID,
        )

        unresolved = journal.begin(_intent(run_id=RUN_ID_2, target="n5"))
        journal.advance(unresolved.id, "PREPARED", "ISSUING")
        journal.advance(
            unresolved.id,
            "ISSUING",
            "UNCERTAIN",
            {"reason": "transport_failure", "outcome": "uncertain"},
        )
        journal.record_usage(
            {
                "run_id": RUN_ID_2,
                "scope_id": SCOPE_ID,
                "request_id": "req-export-estimated",
                "model": "claude-haiku-5-5",
                "effort": "low",
                "upper_bound_micro_usd": 5_000,
            }
        )

        export = journal.export_aggregates(SCOPE_ID, now=FIXED_UTC)
        assert export["v"] == 1
        assert export["local_only"] is True
        assert export["generated_utc"] == format_rfc3339_utc(FIXED_UTC)
        assert export["retention"] == {"receipts_days": 30, "events_days": 7}
        assert export["runs"]["count"] == 2
        assert export["runs"]["state_counts"] == {"ACTIVE": 2}
        assert export["runs"]["terminal_code_counts"] == {}
        assert export["actions"]["count"] == 2
        assert export["actions"]["state_counts"] == {"VERIFIED": 1, "UNCERTAIN": 1}
        assert export["actions"]["op_counts"] == {"click": 2}
        assert export["actions"]["lane_counts"] == {"browser": 2}
        assert export["actions"]["unresolved_count"] == 1
        assert export["actions"]["verified_count"] == 1
        assert export["actions"]["failed_count"] == 0
        assert export["unresolved_count"] == 1
        assert export["events"]["count"] == 7
        assert export["events"]["kind_counts"] == {
            "action_transition": 4,
            "capture": 1,
            "usage_recorded": 2,
        }
        assert export["events"]["stage_totals_ns"] == {"capture": 42}
        assert export["usage"]["count"] == 2
        assert export["usage"]["confirmed_count"] == 1
        assert export["usage"]["estimated_count"] == 1
        assert export["usage"]["confirmed_cost_micro_usd"] == 180
        assert export["usage"]["estimated_cost_micro_usd"] == 5_000
        assert export["usage"]["total_cost_micro_usd"] == 5_180
        assert export["usage"]["tokens"] == {
            "fresh": 1_000,
            "cache_write_5m": 0,
            "cache_read": 2_000,
            "output": 120,
        }
        assert export["usage"]["long_context_invariant_failures"] == 0

        assert journal.export_sanitized(SCOPE_ID, now=FIXED_UTC) == export

        def all_keys(value: Any) -> Iterator[str]:
            if isinstance(value, dict):
                for key, item in value.items():
                    key_text = str(key)
                    yield key_text
                    yield from all_keys(item)
            elif isinstance(value, list):
                for item in value:
                    yield from all_keys(item)

        keys = set(all_keys(export))
        assert keys.isdisjoint(
            {
                "id",
                "run_id",
                "action_id",
                "scope_id",
                "request_id",
                "target_ref",
                "request_digest",
                "external_key",
                "bindings",
                "evidence_ref",
                "check_ref",
                "fields",
                "fields_json",
            }
        )
        serialized = json.dumps(export, sort_keys=True, ensure_ascii=False)
        for forbidden in (
            SCOPE_ID,
            RUN_ID,
            RUN_ID_2,
            verified_id,
            unresolved.id,
            "req-export-exact",
            "req-export-estimated",
            "ev-",
            "n4",
            "n5",
            "email-send-1",
            CANARY,
        ):
            assert forbidden not in serialized
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# 8. Keychain backend regressions and reserved unknown-usage accounting
# ---------------------------------------------------------------------------


class _FaultyKeychainBackend:
    """In-memory backend with configurable read failure / create race."""

    def __init__(self, values: Mapping[str, bytes] | None = None) -> None:
        self.values: dict[str, bytes] = {
            str(key): bytes(value) for key, value in (values or {}).items()
        }
        self.get_error: str | None = None
        self.set_duplicate = False
        self.get_calls = 0
        self.set_calls = 0

    def get(self, name: str) -> bytes | None:
        self.get_calls += 1
        if self.get_error is not None:
            raise KeychainError(self.get_error)
        return self.values.get(name)

    def set(self, name: str, value: bytes) -> None:
        self.set_calls += 1
        if name in self.values:
            raise KeychainError("item already exists; refusing to overwrite")
        if self.set_duplicate:
            self.values[name] = b"concurrent-existing-key-material"
            raise KeychainError("duplicate item; refusing to overwrite")
        self.values[name] = bytes(value)


class _FakeMacOSSecurityAPI:
    """Fake SecItem adapter: create-only add, explicit statuses, no process calls."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], bytes] = {}
        self.copy_status = 0
        self.add_status: int | None = None
        self.copy_calls = 0
        self.add_calls = 0

    def copy_generic_password(self, service: str, account: str) -> tuple[int, bytes | None]:
        self.copy_calls += 1
        if self.copy_status != 0:
            return self.copy_status, None
        key = (service, account)
        if key not in self.items:
            return -25300, None
        return 0, self.items[key]

    def add_generic_password(self, service: str, account: str, value: bytes) -> int:
        self.add_calls += 1
        if self.add_status is not None:
            return self.add_status
        key = (service, account)
        if key in self.items:
            return -25299
        self.items[key] = bytes(value)
        return 0


def test_transient_keychain_read_error_or_lock_never_overwrites_existing_key(
    tmp_path: Path,
) -> None:
    existing = b"existing-journal-key-material-0123456789"
    backend = _FaultyKeychainBackend({JOURNAL_DIGEST_KEY_NAME: existing})
    backend.get_error = "keychain is locked"
    journal = _journal(
        tmp_path / "state-locked",
        keychain=SystemKeychain(backend=backend),
        privacy_hardening=False,
    )
    try:
        assert journal.key_available is False
        assert journal.cross_run_comparison is False
        assert backend.get_calls == 1
        assert backend.set_calls == 0
        assert backend.values[JOURNAL_DIGEST_KEY_NAME] == existing
        receipt = journal.begin(_intent(action_id=ACTION_ID, run_id=RUN_ID, target="n4"))
        assert receipt.request_digest is None
    finally:
        journal.close()

    # Missing key plus read failure also fails closed without attempting create.
    backend_missing = _FaultyKeychainBackend()
    backend_missing.get_error = "keychain interaction not allowed"
    journal_missing = _journal(
        tmp_path / "state-missing-locked",
        keychain=SystemKeychain(backend=backend_missing),
        privacy_hardening=False,
    )
    try:
        assert journal_missing.key_available is False
        assert backend_missing.set_calls == 0
        assert backend_missing.values == {}
    finally:
        journal_missing.close()

    # A create race returning duplicate must not overwrite the concurrent key.
    backend_race = _FaultyKeychainBackend()
    backend_race.set_duplicate = True
    journal_race = _journal(
        tmp_path / "state-race",
        keychain=SystemKeychain(backend=backend_race),
        privacy_hardening=False,
    )
    try:
        assert journal_race.key_available is False
        assert backend_race.set_calls == 1
        assert backend_race.values[JOURNAL_DIGEST_KEY_NAME] == (b"concurrent-existing-key-material")
    finally:
        journal_race.close()

    # FakeKeychain with an existing key and transient read error also preserves it.
    fake = FakeKeychain({JOURNAL_DIGEST_KEY_NAME: existing}, fail_get=True)
    journal_fake = _journal(tmp_path / "state-fake-locked", keychain=fake, privacy_hardening=False)
    try:
        assert journal_fake.key_available is False
        assert fake.snapshot()[JOURNAL_DIGEST_KEY_NAME] == existing
        assert journal_fake.begin(_intent(action_id=ACTION_ID)).request_digest is None
    finally:
        journal_fake.close()


def test_macos_keychain_backend_uses_create_only_in_process_secitem(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    api = _FakeMacOSSecurityAPI()
    backend = MacOSKeychainBackend(api=api)
    keychain = SystemKeychain(backend=backend)
    secret_canary = "SECRET-ARGV-CANARY-do-not-leak"

    def _forbidden_run(*args: object, **kwargs: object) -> Any:
        raise AssertionError("macOS keychain path must not spawn subprocesses")

    monkeypatch.setattr(subprocess, "run", _forbidden_run)
    caplog.set_level(logging.DEBUG)
    env_before = dict(os.environ)
    journal = _journal(
        tmp_path / "state-macos",
        keychain=keychain,
        privacy_hardening=False,
    )
    try:
        assert journal.key_available is True
        item = api.items[(JOURNAL_DIGEST_KEY_NAME, "deskagent")]
        assert len(item) >= 32
        assert item != b""
        assert api.add_calls == 1
        assert secret_canary.encode() not in item
        for value in os.environ.values():
            assert secret_canary not in value
            assert item.hex() not in value
        assert dict(os.environ) == env_before
        assert secret_canary not in caplog.text
    finally:
        journal.close()

    # Locked/transient read error is surfaced and never triggers create/update.
    api.items.clear()
    existing = b"existing-key-in-keychain"
    backend.set(JOURNAL_DIGEST_KEY_NAME, existing)
    add_calls_before = api.add_calls
    api.copy_status = -25308  # errSecInteractionNotAllowed (locked/busy)
    with pytest.raises(KeychainError):
        backend.get(JOURNAL_DIGEST_KEY_NAME)
    assert api.add_calls == add_calls_before
    assert api.items[(JOURNAL_DIGEST_KEY_NAME, "deskagent")] == existing

    # Create-only add: an existing item returns duplicate and is never replaced.
    with pytest.raises(KeychainError):
        backend.set(JOURNAL_DIGEST_KEY_NAME, b"replacement-key-material")
    assert api.items[(JOURNAL_DIGEST_KEY_NAME, "deskagent")] == existing

    # Item-not-found is the only status that returns None; set then adds once.
    api.copy_status = 0
    api.items.clear()
    assert backend.get(JOURNAL_DIGEST_KEY_NAME) is None
    fresh = b"fresh-key-material-1234567890"
    backend.set(JOURNAL_DIGEST_KEY_NAME, fresh)
    assert backend.get(JOURNAL_DIGEST_KEY_NAME) == fresh
    with pytest.raises(KeychainError):
        backend.set(JOURNAL_DIGEST_KEY_NAME, b"other-key-material-1234567890")
    assert api.items[(JOURNAL_DIGEST_KEY_NAME, "deskagent")] == fresh


def test_linux_keychain_backend_keeps_key_out_of_argv_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64

    secret = b"journal-digest-key-secret-material-1234"
    encoded = base64.b64encode(secret).decode("ascii")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((list(args), kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    backend = LinuxSecretToolKeychainBackend(executable="/usr/bin/secret-tool")
    backend.set(JOURNAL_DIGEST_KEY_NAME, secret)
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert encoded not in " ".join(argv)
    assert kwargs.get("input") == encoded
    assert kwargs.get("env") is None
    assert all(encoded not in value for value in os.environ.values())


def test_unknown_usage_accounts_for_reservation_bounds_duplicate_and_reconcile_restart(
    tmp_path: Path,
) -> None:
    # Full-cap unlabelled reservation: unknown interrupted request must not be $0.
    full_dir = tmp_path / "full"
    keychain = FakeKeychain()
    journal = _journal(full_dir, keychain=keychain)
    try:
        journal.reserve(RUN_ID, DEFAULT_TASK_CAP_MICRO_USD)
        full = journal.record_usage(
            {
                "run_id": RUN_ID,
                "scope_id": SCOPE_ID,
                "request_id": "req-full",
                "model": "claude-haiku-5-5",
                "effort": "low",
            }
        )
        assert full.estimated is True
        assert full.cost_micro_usd == DEFAULT_TASK_CAP_MICRO_USD
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.reserved_micro_usd == 0
        assert snapshot.estimated_micro_usd == DEFAULT_TASK_CAP_MICRO_USD
        assert snapshot.remaining_micro_usd == 0
        # Duplicate missing report is idempotent even though remaining changed to 0.
        duplicate = journal.record_usage(
            {
                "run_id": RUN_ID,
                "scope_id": SCOPE_ID,
                "request_id": "req-full",
                "model": "claude-haiku-5-5",
                "effort": "low",
            }
        )
        assert duplicate == full
        assert len(journal.list_usage(RUN_ID)) == 1
        with pytest.raises(UsageConflictError):
            journal.record_usage(
                {
                    "run_id": RUN_ID,
                    "scope_id": SCOPE_ID,
                    "request_id": "req-full",
                    "model": "claude-haiku-5-5",
                    "effort": "low",
                    "upper_bound_micro_usd": 7,
                }
            )
    finally:
        journal.close()

    reopened = _journal(full_dir, keychain=keychain)
    try:
        restored = reopened.budget.snapshot(RUN_ID)
        assert restored.estimated_micro_usd == DEFAULT_TASK_CAP_MICRO_USD
        assert restored.remaining_micro_usd == 0
        assert (
            reopened.record_usage(
                {
                    "run_id": RUN_ID,
                    "scope_id": SCOPE_ID,
                    "request_id": "req-full",
                    "model": "claude-haiku-5-5",
                    "effort": "low",
                }
            )
            == full
        )
        reconciled = reopened.reconcile_usage(
            "req-full",
            {"fresh": 1_000, "cache_write_5m": 0, "cache_read": 2_000, "output": 120},
        )
        assert reconciled.estimated is False
        assert reconciled.cost_micro_usd == 180
        snapshot = reopened.budget.snapshot(RUN_ID)
        assert snapshot.confirmed_micro_usd == 180
        assert snapshot.estimated_micro_usd == 0
        assert snapshot.remaining_micro_usd == DEFAULT_TASK_CAP_MICRO_USD - 180
        with pytest.raises(UsageConflictError):
            reopened.reconcile_usage(
                "req-full",
                {"fresh": 1, "cache_write_5m": 0, "cache_read": 0, "output": 0},
            )
    finally:
        reopened.close()

    reopened_after_reconcile = _journal(full_dir, keychain=keychain)
    try:
        snapshot = reopened_after_reconcile.budget.snapshot(RUN_ID)
        assert snapshot.confirmed_micro_usd == 180
        assert snapshot.estimated_micro_usd == 0
        assert snapshot.remaining_micro_usd == DEFAULT_TASK_CAP_MICRO_USD - 180
    finally:
        reopened_after_reconcile.close()

    # Partial labelled reservation: unknown usage is bounded by its reservation.
    partial_dir = tmp_path / "partial"
    journal = _journal(partial_dir, keychain=keychain)
    try:
        journal.reserve(RUN_ID, 100_000, request_id="req-part")
        part = journal.record_usage(
            {
                "run_id": RUN_ID,
                "scope_id": SCOPE_ID,
                "request_id": "req-part",
                "model": "claude-haiku-5-5",
                "effort": "low",
            }
        )
        assert part.estimated is True
        assert part.cost_micro_usd == 100_000
        snapshot = journal.budget.snapshot(RUN_ID)
        assert snapshot.reserved_micro_usd == 0
        assert snapshot.estimated_micro_usd == 100_000
        assert snapshot.remaining_micro_usd == DEFAULT_TASK_CAP_MICRO_USD - 100_000
        duplicate = journal.record_usage(
            {
                "run_id": RUN_ID,
                "scope_id": SCOPE_ID,
                "request_id": "req-part",
                "model": "claude-haiku-5-5",
                "effort": "low",
            }
        )
        assert duplicate == part
        assert len(journal.list_usage(RUN_ID)) == 1
        assert journal.budget.snapshot(RUN_ID).estimated_micro_usd == 100_000
    finally:
        journal.close()

    reopened_partial = _journal(partial_dir, keychain=keychain)
    try:
        snapshot = reopened_partial.budget.snapshot(RUN_ID)
        assert snapshot.estimated_micro_usd == 100_000
        assert snapshot.remaining_micro_usd == DEFAULT_TASK_CAP_MICRO_USD - 100_000
        assert (
            reopened_partial.record_usage(
                {
                    "run_id": RUN_ID,
                    "scope_id": SCOPE_ID,
                    "request_id": "req-part",
                    "model": "claude-haiku-5-5",
                    "effort": "low",
                }
            )
            == part
        )
        reconciled = reopened_partial.reconcile_usage(
            "req-part",
            {"fresh": 1_000, "cache_write_5m": 0, "cache_read": 2_000, "output": 120},
        )
        assert reconciled.cost_micro_usd == 180
        snapshot = reopened_partial.budget.snapshot(RUN_ID)
        assert snapshot.confirmed_micro_usd == 180
        assert snapshot.estimated_micro_usd == 0
        assert snapshot.remaining_micro_usd == DEFAULT_TASK_CAP_MICRO_USD - 180
    finally:
        reopened_partial.close()


@pytest.mark.parametrize(
    ("lane", "op", "effect"),
    [
        ("browser", "fill", "draft"),
        ("desktop", "fill", "draft"),
        ("desktop", "click", "commit"),
    ],
)
@pytest.mark.parametrize(
    ("phase", "expected_state"),
    [
        ("prepared", ActionState.PREPARED),
        ("issuing", ActionState.ISSUING),
        ("ack", ActionState.ACK),
    ],
)
def test_cu31_sigkill_draft_and_desktop_phases_no_repeat_when_unknown(
    tmp_path: Path,
    lane: str,
    op: str,
    effect: str,
    phase: str,
    expected_state: ActionState,
) -> None:
    # Breaks if SIGKILL recovery repeats an ISSUING/ACK action or blocks re-running
    # a PREPARED action that was certainly never sent.
    data_dir = tmp_path / "state"
    marker = tmp_path / "ready"
    worker = textwrap.dedent(
        """\
        import sys
        import time
        from pathlib import Path

        from deskagent.contracts import Intent
        from deskagent.state import FakeKeychain, Journal

        data_dir, marker, phase, run_id, action_id, scope_id, lane, op, effect = sys.argv[1:10]
        intent = Intent.model_validate(
            {
                "run_id": run_id,
                "action_id": action_id,
                "epoch": 0,
                "lane": lane,
                "op": op,
                "target": "win_10_field_1",
                "bindings": {"value": "draft"},
                "scope_id": scope_id,
                "revision": 0,
                "before": [],
                "after": [],
                "effect": effect,
                "deadline_ns": 1000,
            }
        )
        journal = Journal(data_dir=data_dir, keychain=FakeKeychain())
        receipt = journal.begin(intent)
        if phase == "issuing":
            journal.advance(receipt.id, "PREPARED", "ISSUING")
        elif phase == "ack":
            journal.advance(receipt.id, "PREPARED", "ISSUING")
            journal.advance(
                receipt.id, "ISSUING", "ACK", {"code": "OK", "effect": "confirmed"}
            )
        Path(marker).write_text("ready", encoding="utf-8")
        time.sleep(60)
        """
    )
    action_id = new_uuid4()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            worker,
            str(data_dir),
            str(marker),
            phase,
            RUN_ID,
            action_id,
            SCOPE_ID,
            lane,
            op,
            effect,
        ],
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_for_marker(proc, marker)
        os.kill(proc.pid, signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)

    journal = _journal(data_dir)
    try:
        assert journal.get_receipt(action_id).state is expected_state
        report = journal.recover(SCOPE_ID)
        retry_intent = _intent(
            action_id=new_uuid4(),
            run_id=RUN_ID,
            scope_id=SCOPE_ID,
            target="win_10_field_1",
            op=op,
            lane=lane,
            effect=effect,
        )
        if expected_state is ActionState.PREPARED:
            assert [item.id for item in report.abandoned] == [action_id]
            assert report.unresolved == ()
            assert journal.get_receipt(action_id).state is ActionState.FAILED
            # Certainly not sent: a fresh attempt on the same target is allowed.
            fresh = journal.begin(retry_intent)
            assert fresh.state is ActionState.PREPARED
        else:
            assert report.abandoned == ()
            assert [item.id for item in report.unresolved] == [action_id]
            assert journal.get_receipt(action_id).state is expected_state
            # Outcome unknown: repeating a write on the same target is refused.
            with pytest.raises(ConflictingUnresolvedWrite):
                journal.begin(retry_intent)
    finally:
        journal.close()
