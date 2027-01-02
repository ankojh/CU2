"""SI-4 code requests: webhook, private snapshot, submit/reject and the requested-code gate.

The webhook is a fake ``HTTPSConnection``, every remote is a local bare repository
and every CI answer comes from ``FakeCi``.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from deskagent.improvement import cli
from deskagent.improvement.analyzer import rank_issues
from deskagent.improvement.handoff import expire_open_requests, sanitize_agent_text
from deskagent.improvement.loop import (
    REQUESTED_EDIT_PREFIXES,
    REQUESTED_MAX_DIFF_LINES,
    REQUESTED_MAX_FILES,
    CycleResult,
    ProposalValidationError,
    check_candidate_paths,
)
from deskagent.improvement.publish import check_merge_gate, enqueue_candidate
from deskagent.improvement.sender import SenderConfig, run_sender_once

from .test_improvement_loop import World, clock, git, isolated_git, world
from .test_improvement_publish import (
    FakeCi,
    commit,
    main_sha,
    push_main,
    remote_ref,
    row,
    rows,
    step,
    sync_seed,
    write,
)

__all__ = ["clock", "isolated_git", "world"]  # re-exported pytest fixtures

REV = "abcdeff"
FIX = "src/deskagent/learning/normalize.py"
TEST_FILE = "tests/unit/test_existing.py"
TEST_TEXT = "def test_one():\n    assert 1 == 1\n\n\ndef test_two():\n    assert 2 == 2\n"
UNFIXABLE_TOOLS = ("click", "type_text", "scroll", "press_key")


# --- helpers ----------------------------------------------------------------------


@dataclass
class Webhook:
    """Records every request; answers with ``status``."""

    status: int = 202
    calls: list[tuple[str, str, str, dict[str, str]]] = field(default_factory=list)


@pytest.fixture
def webhook(world: World, monkeypatch: pytest.MonkeyPatch) -> Webhook:
    hook = Webhook()

    class Connection:
        def __init__(self, host: str, timeout: float) -> None:
            pass

        def request(self, method: str, path: str, body: str, headers: dict[str, str]) -> None:
            hook.calls.append((method, path, body, headers))

        def getresponse(self) -> Any:
            return type("Response", (), {"status": hook.status})()

        def close(self) -> None:
            pass

    monkeypatch.setattr("http.client.HTTPSConnection", Connection)
    state = world.config.state_dir
    state.mkdir(exist_ok=True)
    config = state / "handoff.json"
    config.write_text(json.dumps({"url": "https://hooks.example.invalid/hook-secret-path"}))
    config.chmod(0o600)
    monkeypatch.setenv("DESKAGENT_IMPROVEMENT_REPO_CLONE", str(world.clone))
    return hook


def actions(w: World, tools: tuple[str, ...], *, source_rev: str = REV, ms: int = 60_000) -> None:
    """Send six runs in which each named tool call is slow (no built-in fix exists)."""
    w.batches += 1
    runs = w.root / f"runs-{w.batches}"
    runs.mkdir()
    day = w.clock[0].strftime("%Y-%m-%d")
    for n in range(6):
        name = f"act-{w.batches}-{n}"
        events: list[dict[str, Any]] = [{"event": "run_start", "at": 1.0, "origin": "user"}]
        at = 2.0
        for i, tool in enumerate(tools):
            events.append({"event": "action_start", "at": at, "id": str(i), "tool": tool})
            at += ms / 1000
            events.append({"event": "action_end", "at": at, "id": str(i), "tool": tool, "ok": True})
            at += 1
        events.append({"event": "result", "at": at, "ok": True})
        (runs / f"{day}-{name}.jsonl").write_text(
            "".join(json.dumps({"run": name, **e}) + "\n" for e in events)
        )
    result = run_sender_once(
        SenderConfig(
            host="bmbp",
            runs_dir=runs,
            state_dir=w.root / "sender" / str(w.batches),
            source_rev=source_rev,
            inbox_dir=w.config.inbox_dir,
        )
    )
    assert result.ok and result.new_events


def profile_lookup(
    w: World,
    *,
    host: str = "bmbp",
    source_rev: str = REV,
    duration_ms: int = 500,
    runs_count: int = 3,
    driver_warm: bool | None = None,
) -> None:
    """Send verified runs with slow profile lookups (maps to allowlisted normalize.py)."""
    w.batches += 1
    runs = w.root / f"runs-{w.batches}"
    runs.mkdir()
    day = w.clock[0].strftime("%Y-%m-%d")
    for n in range(runs_count):
        name = f"prof-{host}-{source_rev}-{w.batches}-{n}"
        events: list[dict[str, Any]] = [
            {
                "event": "run_start",
                "at": 1.0,
                "origin": "user",
                **({"driver_warm": driver_warm} if driver_warm is not None else {}),
            },
            {
                "event": "cache_event",
                "at": 1.1,
                "tool": "profile_lookup",
                "cache_outcome": "miss",
                "duration_ms": duration_ms,
            },
            {"event": "change_verified", "at": 1.2},
            {"event": "result", "at": 1.3, "ok": True},
        ]
        (runs / f"{day}-{name}.jsonl").write_text(
            "".join(json.dumps({"run": name, **e}) + "\n" for e in events)
        )
    result = run_sender_once(
        SenderConfig(
            host=host,
            runs_dir=runs,
            state_dir=w.root / "sender" / str(w.batches),
            source_rev=source_rev,
            inbox_dir=w.config.inbox_dir,
        )
    )
    assert result.ok and result.new_events


def no_fix_cycle(w: World) -> CycleResult:
    return w.cycle(provider=lambda *_: None)


def records(w: World) -> list[dict[str, Any]]:
    directory = w.config.state_dir / "requests"
    if not directory.exists():
        return []
    return sorted(
        (
            json.loads(p.read_text())
            for p in directory.glob("*.json")
            if not p.name.endswith(".result.json")
        ),
        key=lambda r: str(r["created_at"]),
    )


def record(w: World, rid: str) -> dict[str, Any]:
    (found,) = [r for r in records(w) if r["request_id"] == rid]
    return found


def open_request(w: World, *, source_rev: str = REV) -> str:
    """Two batches of slow profile lookups with no fix: one webhook request."""
    w.telemetry(source_rev=source_rev)
    no_fix_cycle(w)
    w.telemetry(source_rev=source_rev)
    assert "improvement_request_sent" in no_fix_cycle(w).notes
    (found,) = [r for r in records(w) if r["status"] == "open"]
    return str(found["request_id"])


def write_many(files: dict[str, str]) -> Callable[[Path], None]:
    def change(tree: Path) -> None:
        for rel, text in files.items():
            write(rel, text)(tree)

    return change


def agent_push(
    w: World,
    rid: str,
    change: Callable[[Path], None] | None = None,
    *,
    base: str | None = None,
    message: str = "Speed up the lookup",
) -> str:
    """The coding agent's side: its own clone, branch ``improvement/req-ID``, push."""
    agent = w.root / "agent"
    if not agent.exists():
        git(w.root, "clone", "-q", str(w.remote), str(agent))
    git(agent, "fetch", "-q", "origin")
    branch = f"improvement/req-{rid}"
    git(agent, "checkout", "-q", "-B", branch, base or str(record(w, rid)["base_sha"]))
    (change or write(FIX, "FAST = True\n"))(agent)
    git(agent, "add", "-A")
    git(agent, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", message)
    return git(agent, "rev-parse", "HEAD")


def run_cli(w: World, capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, Any]:
    capsys.readouterr()
    code = cli.main(["--state-dir", str(w.config.state_dir), *args])
    return code, json.loads(capsys.readouterr().out)


def submit(
    w: World,
    capsys: pytest.CaptureFixture[str],
    rid: str,
    sha: str,
    *,
    repo: Path | None = None,
    summary: str = "Cache the slow lookup",
) -> tuple[int, Any]:
    return run_cli(
        w,
        capsys,
        "submit-result",
        f"--request-id={rid}",
        f"--repo={repo or (w.root / 'agent')}",
        f"--sha={sha}",
        f"--summary={summary}",
    )


def reject(
    w: World, capsys: pytest.CaptureFixture[str], rid: str, reason: str = "Cannot reproduce"
) -> tuple[int, Any]:
    return run_cli(w, capsys, "reject-request", f"--request-id={rid}", f"--reason={reason}")


def seed(w: World, files: dict[str, str]) -> str:
    sync_seed(w)
    write_many(files)(w.seed)
    git(w.seed, "add", "-A")
    git(w.seed, "commit", "-qm", "seed files")
    git(w.seed, "push", "-q", "origin", "main")
    return main_sha(w)


def gate(
    w: World,
    change: Callable[[Path], None],
    *,
    allowed_prefixes: tuple[str, ...] = REQUESTED_EDIT_PREFIXES,
) -> tuple[bool, str]:
    w.batches += 1
    sha = commit(w, change, f"improvement/gate-{w.batches}")
    return check_merge_gate(
        w.clone,
        main_sha(w),
        sha,
        allowed_prefixes=allowed_prefixes,
        max_files=REQUESTED_MAX_FILES,
        max_diff_lines=REQUESTED_MAX_DIFF_LINES,
        requested_code=True,
    )


def merge(w: World) -> str:
    ci = FakeCi()
    assert step(w, ci).status == "pushed"
    assert step(w, ci).status == "merged"
    return main_sha(w)


# --- request to merged change -----------------------------------------------------


def test_request_becomes_a_merged_change(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    base = main_sha(world)
    rid = open_request(world)

    ((method, path, body, headers),) = webhook.calls
    assert (method, path) == ("POST", "/hook-secret-path")
    assert json.loads(body) == {"event": "cu2.improvement_requested", "request_id": rid}
    assert headers == {"Content-Type": "application/json", "Idempotency-Key": rid}

    directory = world.config.state_dir / "requests"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE((directory / f"{rid}.json").stat().st_mode) == 0o600
    snapshot = record(world, rid)
    assert snapshot["finding_id"].startswith("fnd_")
    assert (snapshot["stage"], snapshot["base_sha"]) == ("profile_lookup", base)
    assert snapshot["flow"]
    assert snapshot["counts"]["count"] == 6
    assert set(snapshot["counts"]) >= {"timeout_count", "failure_count", "retry_count"}
    assert snapshot["p50_ms"] == snapshot["p95_ms"] == 500
    assert snapshot["samples_ms"] and set(snapshot["samples_ms"]) == {500}
    assert isinstance(snapshot["top_errors"], list)
    assert snapshot["code_location"]
    assert snapshot["limits"] == {
        "allowed_prefixes": list(REQUESTED_EDIT_PREFIXES),
        "max_files": 10,
        "max_diff_lines": 400,
        "allow_tests": False,
        "single_commit_only": True,
        "local_submission_only": True,
    }
    assert snapshot["success_metric"]["name"] == "profile_lookup.p50_ms"
    assert snapshot["success_metric"]["baseline_p50_ms"] == 500

    sha = agent_push(world, rid, write(FIX, "FAST = True\n"))
    code, result = submit(world, capsys, rid, sha, summary="zebra-marker summary")
    assert code == 0, result
    assert (result["ok"], result["already_submitted"], result["rebase_needed"]) == (
        True,
        False,
        False,
    )
    assert record(world, rid)["status"] == "submitted"
    queued = row(world)
    assert (queued["state"], queued["requested_code"]) == ("tested", 1)
    assert (queued["baseline_stage"], queued["baseline_live_p50_ms"]) == ("profile_lookup", 500.0)

    assert remote_ref(world, f"improvement/req-{rid}") is None
    ci = FakeCi()
    first = step(world, ci)
    assert (first.status, first.detail) == ("pushed", None)
    assert main_sha(world) == base
    second = step(world, ci)
    assert (second.status, second.release_status) == ("merged", "advanced")
    assert main_sha(world) == remote_ref(world, "release") == sha
    assert sha in ci.calls

    # The pipeline adds no commit and no ref that could carry log data or notes.
    assert git(world.remote, "log", "--format=%B", f"{base}..main").strip() == (
        "Speed up the lookup"
    )
    refs = git(world.remote, "for-each-ref", "--format=%(refname)").split()
    assert sorted(refs) == [
        f"refs/heads/improvement/req-{rid}",
        "refs/heads/main",
        "refs/heads/release",
    ]
    published = git(world.remote, "log", "--all", "--format=%B%n%an%n%ae")
    for private in ("bmbp", "profile_lookup", "zebra-marker", "hooks.example", "500"):
        assert private not in published + " ".join(refs).replace(rid, "")


def test_rejection_frees_the_slot_without_re_requesting(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    code, result = reject(world, capsys, rid)
    assert (code, result) == (0, {"ok": True, "status": "rejected", "request_id": rid})
    assert record(world, rid)["reject_reason"] == "Cannot reproduce"

    push_main(world)  # a new base must not make the same evidence eligible again
    world.telemetry(source_rev=REV)
    no_fix_cycle(world)
    assert [r["status"] for r in records(world)] == ["rejected"]
    assert len(webhook.calls) == 1

    # The slot is free for a different allowlisted finding.
    profile_lookup(world, driver_warm=True, runs_count=6)
    assert "improvement_request_sent" in no_fix_cycle(world).notes
    assert sorted(r["status"] for r in records(world)) == ["open", "rejected"]


def test_expiry_after_a_day(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    created = world.clock[0]
    state = world.config.state_dir
    assert expire_open_requests(state, now=created + timedelta(hours=24, seconds=-1)) == []

    sha = agent_push(world, rid)
    world.clock[0] += timedelta(hours=24)
    result = no_fix_cycle(world)
    assert "improvement_request_expired" in result.notes
    assert record(world, rid)["status"] == "expired"

    for code, out in (submit(world, capsys, rid, sha), reject(world, capsys, rid)):
        assert (code, out["error"]) == (2, "request_expired")
    assert rows(world) == []

    world.telemetry(source_rev=REV)
    no_fix_cycle(world)
    assert [r["status"] for r in records(world)] == ["expired"]
    assert len(webhook.calls) == 1
    profile_lookup(world, driver_warm=True, runs_count=6)
    assert "improvement_request_sent" in no_fix_cycle(world).notes


def test_one_open_request_and_three_a_day(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    def next_cycle() -> None:
        profile_lookup(world, source_rev=REV, runs_count=6, driver_warm=True)
        profile_lookup(world, source_rev=REV, runs_count=6, driver_warm=False)
        profile_lookup(world, source_rev=REV, runs_count=6, driver_warm=None)
        profile_lookup(world, source_rev="1234567", runs_count=6, driver_warm=True)
        no_fix_cycle(world)

    next_cycle()
    next_cycle()
    next_cycle()
    assert [r["status"] for r in records(world)] == ["open"]
    assert len(webhook.calls) == 1

    # Close one by rejection, one by submission, one by expiry.
    first = records(world)[0]["request_id"]
    assert reject(world, capsys, first)[0] == 0
    next_cycle()
    (second,) = [r["request_id"] for r in records(world) if r["status"] == "open"]
    assert submit(world, capsys, second, agent_push(world, second))[0] == 0
    next_cycle()
    (third,) = [r["request_id"] for r in records(world) if r["status"] == "open"]
    assert expire_open_requests(
        world.config.state_dir, now=world.clock[0] + timedelta(hours=25)
    ) == [third]
    next_cycle()
    assert sorted(r["status"] for r in records(world)) == ["expired", "rejected", "submitted"]
    assert len(webhook.calls) == 3

    world.clock[0] += timedelta(days=1)
    next_cycle()
    assert len(records(world)) == 4
    assert len(webhook.calls) == 4


# --- refused submissions ----------------------------------------------------------


def test_bad_submissions_are_refused_and_change_nothing(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    base = main_sha(world)

    def refused(error: str, outcome: tuple[int, Any]) -> None:
        code, out = outcome
        assert (code, out["ok"], out["error"]) == (2, False, error), out
        assert out["message"]

    sha = agent_push(world, rid)
    refused("commit_not_found", submit(world, capsys, rid, "a" * 40))
    unknown = "0" * 24
    refused("unknown_request_id", submit(world, capsys, unknown, sha))
    refused("unknown_request_id", reject(world, capsys, unknown))
    for bad in ("nope", "../" + "a" * 21, "g" * 24):
        refused("invalid_request_id", submit(world, capsys, bad, sha))
        refused("invalid_request_id", reject(world, capsys, bad))
    for bad in (sha[:12], "z" * 40):
        refused("invalid_sha", submit(world, capsys, rid, bad))
    refused("commit_already_in_main", submit(world, capsys, rid, base, repo=world.seed))

    orphan = world.root / "orphan"
    git(world.root, "init", "-q", "-b", "main", str(orphan))
    write(FIX, "x = 1\n")(orphan)
    git(orphan, "add", "-A")
    git(orphan, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "x")
    refused(
        "not_single_commit",
        submit(world, capsys, rid, git(orphan, "rev-parse", "HEAD"), repo=orphan),
    )

    assert record(world, rid)["status"] == "open"
    assert rows(world) == []
    assert main_sha(world) == base


def test_repeated_submission_is_harmless_and_a_different_one_fails(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    sha = agent_push(world, rid)
    assert submit(world, capsys, rid, sha)[0] == 0
    before = record(world, rid)

    code, again = submit(world, capsys, rid, sha)
    assert (code, again["ok"], again["already_submitted"]) == (0, True, True)
    assert again["candidate_id"] == before["candidate_id"]

    other = agent_push(world, rid, write(FIX, "FAST = 2\n"))
    code, out = submit(world, capsys, rid, other)
    assert (code, out["error"]) == (2, "request_already_submitted")
    code, out = reject(world, capsys, rid)
    assert (code, out["error"]) == (2, "request_submitted")
    assert record(world, rid) == before
    assert len(rows(world)) == 1


# --- moved main and the lock ------------------------------------------------------


def test_branch_on_the_old_base_is_rebased_and_merged(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    base = main_sha(world)
    sha = agent_push(world, rid)
    moved = push_main(world)

    code, out = submit(world, capsys, rid, sha)
    assert (code, out["rebase_needed"], out["base_sha"]) == (0, True, base)
    ci = FakeCi()
    assert step(world, ci).status == "rebased_and_pushed"
    assert step(world, ci).status == "merged"
    assert git(world.remote, "rev-parse", "main^") == moved
    assert git(world.remote, "show", f"main:{FIX}") == "FAST = True"


def test_conflicting_branch_on_the_old_base_is_held(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    sha = agent_push(world, rid)
    moved = push_main(world, FIX, "FAST = False\n")
    assert submit(world, capsys, rid, sha)[0] == 0
    assert step(world, FakeCi()).status == "held"
    assert (row(world)["state"], row(world)["hold_reason"]) == ("held", "rebase_conflict")
    assert main_sha(world) == moved
    assert step(world, FakeCi()).status == "idle"


@pytest.fixture
def held_lock(world: World) -> Iterator[Callable[[], int]]:
    fds: list[int] = []

    def take() -> int:
        fd = os.open(world.config.state_dir / "cycle.lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        fds.append(fd)
        return fd

    yield take
    for fd in fds:
        os.close(fd)


def test_a_running_cycle_blocks_submit_and_reject(
    world: World,
    webhook: Webhook,
    capsys: pytest.CaptureFixture[str],
    held_lock: Callable[[], int],
) -> None:
    rid = open_request(world)
    sha = agent_push(world, rid)
    path = world.config.state_dir / "requests" / f"{rid}.json"
    before = path.read_bytes()
    held_lock()
    for code, out in (submit(world, capsys, rid, sha), reject(world, capsys, rid)):
        assert (code, out["error"]) == (2, "cycle_locked")
    assert path.read_bytes() == before
    assert rows(world) == []


# --- disabled features and reverted findings --------------------------------------


def insert_reverted(w: World, stage: str, rev: str, state: str = "reverted") -> None:
    with w.store() as store:
        (finding,) = {i.finding_id for i in rank_issues(store, limit=50) if i.stage == stage}
        store.conn.execute(
            "INSERT INTO candidates(dedupe_key, finding_id, state, base_sha, candidate_sha,"
            " merged_sha, release_rev, branch_name, kind, created_at, updated_at)"
            " VALUES('old', ?, ?, ?, ?, ?, ?, 'improvement/old', 'change',"
            " '2000-01-01T00:00:00Z', '2000-01-01T00:00:00Z')",
            (finding, state, rev, rev, rev, rev),
        )


def test_disabled_feature_does_not_block_other_requests(world: World, webhook: Webhook) -> None:
    # The disabled finding ranks first, so the cycle reports it as deduped.
    (world.config.state_dir / "handoff.json").rename(world.config.state_dir / "handoff.off")
    world.telemetry(source_rev=REV, duration_ms=500_000)
    world.telemetry(source_rev=REV, duration_ms=500_000)
    profile_lookup(world, duration_ms=5_000, runs_count=6, driver_warm=True)
    world.cycle(max_candidates_per_day=0)
    with world.store() as store:
        (reverted_fid,) = {
            i.finding_id
            for i in rank_issues(store, limit=50)
            if i.stage == "profile_lookup" and i.warm_class == "unknown"
        }
        store.conn.execute(
            "INSERT INTO candidates(dedupe_key, finding_id, state, base_sha, candidate_sha,"
            " merged_sha, release_rev, branch_name, kind, created_at, updated_at)"
            " VALUES('old', ?, 'reverted', ?, ?, ?, ?, 'improvement/old', 'change',"
            " '2000-01-01T00:00:00Z', '2000-01-01T00:00:00Z')",
            (reverted_fid, main_sha(world), main_sha(world), main_sha(world), main_sha(world)),
        )
        store.set_flag("disabled_features", ["profile_cache"])
        assert rank_issues(store, limit=10)[0].warm_class == "unknown"
    (world.config.state_dir / "handoff.off").rename(world.config.state_dir / "handoff.json")

    world.telemetry(source_rev=REV, duration_ms=500_000)
    profile_lookup(world, duration_ms=5_000, runs_count=6, driver_warm=True)
    result = world.cycle()
    assert result.candidate_status == "deduped_or_cooling"
    assert "improvement_request_sent" in result.notes
    (found,) = records(world)
    assert found["warm_class"] == "warm"


@pytest.mark.parametrize("state", ["reverted", "rolled_back"])
@pytest.mark.parametrize("evidence", ["same", "older", "newer"])
def test_reverted_finding_needs_strictly_newer_evidence(
    world: World, webhook: Webhook, evidence: str, state: str
) -> None:
    older = main_sha(world)
    reverted = push_main(world, "a.txt", "a\n")
    newer = push_main(world, "b.txt", "b\n")
    rev = {"same": reverted, "older": older, "newer": newer}[evidence]
    git(world.clone, "fetch", "-q", "origin")

    world.telemetry(source_rev=rev)
    world.cycle(max_candidates_per_day=0)
    insert_reverted(world, "profile_lookup", reverted, state)
    world.telemetry(source_rev=rev)
    no_fix_cycle(world)
    assert len(webhook.calls) == (1 if evidence == "newer" else 0)


# --- protected paths and limits ---------------------------------------------------

PROTECTED = [
    *(
        f"mac/DeskAgent/{name}"
        for name in (
            "Permissions.swift",
            "Bridge.swift",
            "SessionController.swift",
            "TaskControls.swift",
            "InputWatch.swift",
            "DocumentGuard.swift",
            "ActionLeases.swift",
            "PanelClickGate.swift",
            "CloudSpendLedger.swift",
            "SpeakingGate.swift",
            "UpdaterMenu.swift",
            "DrawService.swift",
            "DrawWire.swift",
            "DeskAgent.entitlements",
            "Info.plist",
        )
    ),
    "scripts/deskagent_updater.py",
    *(
        f"src/deskagent/{name}"
        for name in (
            "state/budget.py",
            "state/receipts.py",
            "runtime/lease.py",
            "drivers/desktop/watcher.py",
            "drivers/desktop/macos.py",
            "drivers/desktop/linux_x11.py",
            "drivers/tools/workspace.py",
            "operator/config.py",
            "operator/session.py",
            "planner/usage.py",
            "claude_mcp.py",
        )
    ),
    "conftest.py",
    "src/deskagent/conftest.py",
    "tests/conftest.py",
    "tests/pytest.ini",
    "pytest.ini",
    "pyproject.toml",
]


@pytest.mark.parametrize("path", PROTECTED)
def test_protected_paths_stay_blocked(path: str) -> None:
    with pytest.raises(ProposalValidationError, match="prohibited"):
        check_candidate_paths(
            path,
            allowed_prefixes=("src/", "mac/", "scripts/", path),
            allow_test_additions=True,
        )


@pytest.mark.parametrize(
    "path",
    [
        "src/deskagent/improvement/cache.py",
        "src/deskagent/improvement/cache_config.json",
        "src/deskagent/learning/normalize.py",
        "mac/DeskAgent/SceneReader.swift",
        "mac/DeskAgent/FrontWindow.swift",
    ],
)
def test_built_in_fix_paths_stay_allowed(path: str) -> None:
    assert check_candidate_paths(path) == path
    if path in REQUESTED_EDIT_PREFIXES:
        assert check_candidate_paths(path, allowed_prefixes=REQUESTED_EDIT_PREFIXES) == path
    else:
        with pytest.raises(ProposalValidationError, match="allowlist"):
            check_candidate_paths(path, allowed_prefixes=REQUESTED_EDIT_PREFIXES)


def test_protected_path_submission_is_held(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    base = main_sha(world)
    sha = agent_push(world, rid, write("mac/DeskAgent/Permissions.swift", "let a = 1\n"))
    code, out = submit(world, capsys, rid, sha)
    assert (code, out["error"]) == (2, "gate_failed")
    assert out["reason"].startswith("disallowed_path"), out
    assert rows(world) == []
    assert remote_ref(world, f"improvement/req-{rid}") is None
    assert main_sha(world) == base


@pytest.mark.parametrize(
    ("files", "lines", "reason"),
    [
        (10, 40, "ok"),
        (11, 1, "too_many_files:11>10"),
        (1, 400, "ok"),
        (1, 401, "too_many_lines:401>400"),
    ],
)
def test_requested_code_limits(world: World, files: int, lines: int, reason: str) -> None:
    change = write_many(
        {f"src/deskagent/learning/n{n}.py": "x = 1\n" * lines for n in range(files)}
    )
    assert gate(world, change, allowed_prefixes=("src/deskagent/learning/",)) == (
        reason == "ok",
        reason,
    )


# --- diffs in mixed ordinary/safety files -----------------------------------------


def padding(prefix: str, count: int = 25) -> str:
    return "".join(f"{prefix}{n} = {n}\n" for n in range(count))


def swift(signature: str, body_extra: str = "") -> str:
    body = "".join(f"    let v{n} = {n}\n" for n in range(25))
    return f"{signature} {{\n{body}{body_extra}}}\n"


@pytest.mark.parametrize("name", ["PromptAgent.swift", "App.swift", "TaskCoordinator.swift"])
@pytest.mark.parametrize(
    ("before", "old", "new"),
    [
        (padding("let a"), "let a12 = 12\n", "let a12 = requestApproval()\n"),
        (padding("let a") + "stop()\n" + padding("let b"), "stop()\n", "noop()\n"),
        ("// owner takeover\n" + padding("let a"), "let a8 = 8\n", "let a8 = 80\n"),
        (swift("func checkPermission()"), "let v20 = 20\n", "let v20 = 200\n"),
    ],
    ids=["added-line", "removed-line", "context-window", "enclosing-func"],
)
def test_swift_safety_changes_are_held(
    world: World, name: str, before: str, old: str, new: str
) -> None:
    path = f"mac/DeskAgent/{name}"
    seed(world, {path: before})
    ok, reason = gate(
        world,
        write(path, before.replace(old, new)),
        allowed_prefixes=("src/deskagent/learning/", "mac/DeskAgent/"),
    )
    assert not ok and reason.startswith("safety_"), reason


@pytest.mark.parametrize(
    ("before", "old", "new"),
    [
        (padding("A"), "A12 = 12\n", "A12 = approval_token\n"),
        (padding("A") + "gate = 1\n" + padding("B"), "gate = 1\n", "other = 1\n"),
        ("# takeover\n" + padding("A"), "A8 = 8\n", "A8 = 80\n"),
        (
            "def check_approval():\n" + "".join(f"    v{n} = {n}\n" for n in range(25)),
            "v20 = 20\n",
            "v20 = 200\n",
        ),
    ],
    ids=["added-line", "removed-line", "context-window", "enclosing-def"],
)
def test_python_safety_changes_are_held(world: World, before: str, old: str, new: str) -> None:
    seed(world, {FIX: before})
    ok, reason = gate(
        world,
        write(FIX, before.replace(old, new)),
        allowed_prefixes=("src/deskagent/learning/", "mac/DeskAgent/"),
    )
    assert not ok and reason.startswith("safety_"), reason


@pytest.mark.parametrize(
    ("path", "before", "old", "new"),
    [
        (
            "mac/DeskAgent/PromptAgent.swift",
            swift("func requestApproval()") + "\n" + swift("func formatTitle()"),
            "let v20 = 20\n}\n\nfunc formatTitle() {\n",
            "let v20 = 20\n}\n\nfunc formatTitle() {\n",
        ),
        (FIX, "def approve():\n    pass\n\n\n" + padding("A", 40), "A30 = 30\n", "A30 = 31\n"),
    ],
    ids=["swift", "python"],
)
def test_harmless_change_far_from_safety_code_passes(
    world: World, path: str, before: str, old: str, new: str
) -> None:
    after = before.replace(old, new)
    if after == before:  # swift: edit the last line of the second, harmless function
        head, _, tail = before.rpartition("let v20 = 20\n")
        after = head + "let v20 = 21\n" + tail
    seed(world, {path: before})
    assert gate(
        world, write(path, after), allowed_prefixes=("src/deskagent/learning/", "mac/DeskAgent/")
    ) == (True, "ok")


# --- test additions ---------------------------------------------------------------


def test_added_tests_are_refused(world: World) -> None:
    seed(world, {TEST_FILE: TEST_TEXT})
    ok, reason = gate(
        world,
        write_many({"tests/unit/test_new.py": "def test_new():\n    assert True\n"}),
    )
    assert not ok and reason.startswith("disallowed_path:"), (ok, reason)


def _append(text: str) -> Callable[[Path], None]:
    return write(TEST_FILE, TEST_TEXT + text)


def _delete(tree: Path) -> None:
    (tree / TEST_FILE).unlink()


def _rename(tree: Path) -> None:
    git(tree, "mv", TEST_FILE, "tests/unit/test_renamed.py")


def _mode(tree: Path) -> None:
    (tree / TEST_FILE).chmod(0o755)


def _symlink(tree: Path) -> None:
    (tree / "tests/unit/test_link.py").symlink_to("test_existing.py")


def _submodule(tree: Path) -> None:
    sha = git(tree, "rev-parse", "HEAD")
    git(tree, "update-index", "--add", "--cacheinfo", f"160000,{sha},tests/vendored")


def _binary(tree: Path) -> None:
    (tree / "tests/unit/blob.bin").write_bytes(b"\x00\x01\x02")


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (write(TEST_FILE, TEST_TEXT.replace("2 == 2", "True")), "disallowed_path"),
        (write(TEST_FILE, TEST_TEXT.split("\n\n\n")[0] + "\n"), "disallowed_path"),
        (write(TEST_FILE, TEST_TEXT.rstrip("\n")), "disallowed_path"),
        (_delete, "disallowed_path"),
        (write("tests/unit/conftest.py", "x = 1\n"), "disallowed_path"),
        (_append("\n@pytest.mark.skip\ndef test_3():\n    pass\n"), "disallowed_path"),
        (_append("\n@pytest.mark.xfail\ndef test_3():\n    pass\n"), "disallowed_path"),
        (_append("\npytestmark = []\n"), "disallowed_path"),
        (write("tests/unit/test_new.py", "pytestmark = []\n"), "disallowed_path"),
        (_append("\ndef pytest_runtest_call():\n    pass\n"), "disallowed_path"),
        (write("tests/unit/test_new.py", "def pytest_configure():\n    pass\n"), "disallowed_path"),
        (_rename, "rename_or_copy"),
        (_mode, "mode_change"),
        (_symlink, "symlink"),
        (_submodule, "submodule"),
        (_binary, "disallowed_path"),
    ],
    ids=[
        "edited-line",
        "removed-test",
        "removed-newline",
        "deleted-file",
        "conftest",
        "skip",
        "xfail",
        "pytestmark-existing",
        "pytestmark-new",
        "hook-existing",
        "hook-new",
        "rename",
        "mode",
        "symlink",
        "submodule",
        "binary",
    ],
)
def test_other_test_changes_are_held(
    world: World, change: Callable[[Path], None], reason: str
) -> None:
    seed(world, {TEST_FILE: TEST_TEXT})
    ok, got = gate(world, change)
    assert not ok and got.startswith(reason), got


def test_edited_existing_test_submission_is_held(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    seed(world, {TEST_FILE: TEST_TEXT})
    rid = open_request(world)
    base = main_sha(world)
    sha = agent_push(world, rid, write(TEST_FILE, TEST_TEXT.replace("2 == 2", "True")))
    code, out = submit(world, capsys, rid, sha)
    assert (code, out["error"]) == (2, "gate_failed")
    assert "disallowed_path" in out["reason"], out
    assert rows(world) == []
    assert remote_ref(world, f"improvement/req-{rid}") is None
    assert main_sha(world) == base


def test_revert_of_a_requested_change_removes_its_added_test(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    del webhook, capsys
    base = main_sha(world)
    git(world.seed, "fetch", "-q", "origin")
    git(world.seed, "checkout", "-q", "-B", "old-req", base)
    write_many(
        {FIX: "FAST = True\n", "tests/unit/test_new.py": "def test_new():\n    assert 1 == 1\n"}
    )(world.seed)
    git(world.seed, "add", "-A")
    git(
        world.seed,
        "-c",
        "user.name=A",
        "-c",
        "user.email=a@local.invalid",
        "commit",
        "-qm",
        "Legacy requested change",
    )
    sha = git(world.seed, "rev-parse", "HEAD")
    git(world.seed, "push", "-q", "origin", f"{sha}:refs/heads/main")
    git(world.clone, "fetch", "-q", "origin")
    with world.store() as store:
        cid = enqueue_candidate(
            store,
            finding_id="fnd_legacy",
            base_sha=base,
            candidate_sha=sha,
            branch_name="improvement/req-legacy",
            allowed_prefixes=REQUESTED_EDIT_PREFIXES,
            requested_code=True,
        )
        store.conn.execute(
            "UPDATE candidates SET state = 'regressed', merged_sha = ?, release_rev = ?"
            " WHERE id = ?",
            (sha, sha, cid),
        )

    ci = FakeCi()
    assert step(world, ci).status == "pushed", row(world)["hold_reason"]
    assert step(world, ci).status == "merged"
    assert [r["state"] for r in rows(world)] == ["reverted", "merged"]
    assert git(world.remote, "ls-tree", "-r", "--name-only", "main", "tests", FIX) == ""


# --- sanitization and reporting ---------------------------------------------------

SENSITIVE = [
    "see https://example.invalid/x",
    "log at /Users/someone/run.jsonl",
    "key sk-abcdef123456",
    "mail someone@example.invalid",
    "bell \x07 here",
]


@pytest.mark.parametrize("text", [*SENSITIVE, "", " \n "])
def test_sensitive_or_empty_notes_are_refused(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    rid = open_request(world)
    sha = agent_push(world, rid)
    code, out = submit(world, capsys, rid, sha, summary=text)
    assert (code, out["error"]) == (2, "invalid_summary")
    code, out = reject(world, capsys, rid, text)
    assert (code, out["error"]) == (2, "invalid_reason")
    assert record(world, rid)["status"] == "open"
    assert rows(world) == []


def test_notes_become_one_bounded_line(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    assert sanitize_agent_text(" a\r\n\tb  c ") == "a b c"
    assert sanitize_agent_text("y" * 500) == "y" * 200
    rid = open_request(world)
    assert reject(world, capsys, rid, "first\nsecond " + "z" * 300)[0] == 0
    stored = record(world, rid)["reject_reason"]
    assert stored.startswith("first second z") and len(stored) == 200


@pytest.mark.parametrize("line", SENSITIVE[:4])
def test_sensitive_commit_message_is_held(world: World, line: str) -> None:
    world.batches += 1
    base = main_sha(world)
    git(world.clone, "fetch", "-q", "origin")
    tree = world.root / "author"
    git(world.clone, "worktree", "add", "-q", "-b", "improvement/msg", str(tree), "origin/main")
    write(FIX, "x = 1\n")(tree)
    git(tree, "add", "-A")
    git(
        tree,
        "-c",
        "user.name=A",
        "-c",
        "user.email=a@local.invalid",
        "commit",
        "-qm",
        f"Speed up\n\n{line}",
    )
    sha = git(tree, "rev-parse", "HEAD")
    kwargs: dict[str, Any] = {"allowed_prefixes": REQUESTED_EDIT_PREFIXES}
    assert check_merge_gate(world.clone, base, sha, requested_code=True, **kwargs) == (
        False,
        "sensitive_commit_message",
    )


def test_status_and_digest_show_requests_without_secrets(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    finished = open_request(world)
    sha = agent_push(world, finished)
    assert submit(world, capsys, finished, sha, summary="Fewer disk-read calls")[0] == 0
    profile_lookup(world, driver_warm=True, runs_count=6)
    result = no_fix_cycle(world)
    (current,) = [r["request_id"] for r in records(world) if r["status"] == "open"]
    # A cycle writes its digest before it requests, so the new one shows up next time.
    profile_lookup(world, driver_warm=True, runs_count=3)
    result = no_fix_cycle(world)

    code, status = run_cli(world, capsys, "status")
    assert code == 0
    requests = status["requests"]
    assert [r["request_id"] for r in requests["open"]] == [current]
    assert [(r["request_id"], r["result_summary"]) for r in requests["finished"]] == [
        (finished, "Fewer disk-read calls")
    ]
    assert requests["counts"] == {
        "open": 1,
        "submitted": 1,
        "rejected": 0,
        "expired": 0,
        "undelivered": 0,
    }

    evidence_text = Path(str(result.evidence_path)).read_text()
    markdown = Path(str(result.digest_path)).read_text()
    evidence = json.loads(evidence_text)
    assert [r["request_id"] for r in evidence["requests"]["open"]] == [current]
    assert [r["request_id"] for r in evidence["requests"]["finished"]] == [finished]
    assert "## Code Requests" in markdown
    assert current in markdown and finished in markdown
    for output in (json.dumps(status), evidence_text, markdown):
        assert "hooks.example" not in output
        assert "hook-secret-path" not in output


def test_submit_result_refuses_multiple_commits_and_merge_commit(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    base = str(record(world, rid)["base_sha"])
    agent = world.root / "agent_multi"
    git(world.root, "clone", "-q", str(world.remote), str(agent))
    branch = f"improvement/req-{rid}"
    git(agent, "checkout", "-q", "-B", branch, base)
    write(FIX, "STEP = 1\n")(agent)
    git(agent, "add", "-A")
    git(agent, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "first")
    write(FIX, "STEP = 2\n")(agent)
    git(agent, "add", "-A")
    git(agent, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "second")
    tip = git(agent, "rev-parse", "HEAD")

    code, out = submit(world, capsys, rid, tip, repo=agent)
    assert (code, out["error"]) == (2, "not_single_commit_on_base")
    assert record(world, rid)["status"] == "open"
    assert rows(world) == []

    # Merge commit is also refused.
    git(agent, "checkout", "-q", "-B", "side-tmp", base)
    write("src/deskagent/learning/side.py", "S = 1\n")(agent)
    git(agent, "add", "-A")
    git(agent, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "side")
    side = git(agent, "rev-parse", "HEAD")
    git(agent, "checkout", "-q", "-B", branch, base)
    write(FIX, "M = 1\n")(agent)
    git(agent, "add", "-A")
    git(agent, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "left")
    git(
        agent,
        "-c",
        "user.name=A",
        "-c",
        "user.email=a@local.invalid",
        "merge",
        "-q",
        "--no-ff",
        "-m",
        "merge",
        side,
    )
    merge_tip = git(agent, "rev-parse", "HEAD")

    code, out = submit(world, capsys, rid, merge_tip, repo=agent)
    assert (code, out["error"]) == (2, "not_single_commit")
    assert record(world, rid)["status"] == "open"
    assert rows(world) == []
