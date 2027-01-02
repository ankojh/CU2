"""End-to-end improvement cycles against a temporary bare remote and dedicated clone."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from deskagent.improvement import loop
from deskagent.improvement.analyzer import RankedIssue, recompute_affected_runs
from deskagent.improvement.loop import (
    BenchmarkResult,
    CycleConfig,
    CycleResult,
    ProposalEdit,
    ProposalInput,
    ProposalOutput,
    mark_candidate_released,
    rollback_candidate,
    run_cycle,
)
from deskagent.improvement.sender import SenderConfig, run_sender_once
from deskagent.improvement.store import ImprovementStore

CONFIG_REL = "src/deskagent/improvement/cache_config.json"
DISABLED_CONFIG = (
    json.dumps(
        {
            "profile_cache_enabled": False,
            "profile_cache_max_entries": 16,
            "profile_cache_ttl_s": 5,
        },
        indent=2,
    )
    + "\n"
)
CHECK_ENABLED = (
    "import json,sys;"
    f"sys.exit(0 if json.load(open('{CONFIG_REL}'))['profile_cache_enabled'] else 1)"
)
PASSING = (sys.executable, "-c", CHECK_ENABLED)
FAILING = (sys.executable, "-c", "raise SystemExit(3)")
# Real wall time keeps event capture, retention and candidate timestamps coherent.
NOW = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True, timeout=30
    ).stdout.strip()


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> list[datetime]:
    """Candidate rows follow the same injected time as run_cycle(now_utc=...)."""
    now = [NOW]
    monkeypatch.setattr(loop, "utc_now_iso", lambda: now[0].strftime("%Y-%m-%dT%H:%M:%SZ"))
    return now


@dataclass
class World:
    root: Path
    remote: Path
    seed: Path
    clone: Path
    config: CycleConfig
    clock: list[datetime]
    batches: int = field(default=0)

    def telemetry(self, *, duration_ms: int = 500, source_rev: str = "unknown") -> None:
        """Send three verified runs with a slow profile lookup through the real sender."""
        self.batches += 1
        runs = self.root / f"runs-{self.batches}"
        runs.mkdir()
        day = NOW.strftime("%Y-%m-%d")
        for n in range(3):
            name = f"{source_rev}-{self.batches}-{n}"
            events: list[dict[str, Any]] = [
                {"event": "run_start", "at": 1.0},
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
                host="bmbp",
                runs_dir=runs,
                state_dir=self.root / "sender" / str(self.batches),
                source_rev=source_rev,
                inbox_dir=self.config.inbox_dir,
            )
        )
        assert result.ok and result.new_events == 12

    def cycle(self, *, bench: tuple[float, float] | None = (10.0, 1.0), **kw: Any) -> CycleResult:
        provider = kw.pop("provider", None)
        kw_fetcher = kw.pop("research_fetcher", None)
        config = replace(self.config, **kw)

        def benchmark(worktree: Path, issue: RankedIssue) -> BenchmarkResult:
            assert bench is not None
            enabled = json.loads((worktree / CONFIG_REL).read_text())["profile_cache_enabled"]
            return BenchmarkResult(f"{issue.stage}.p50_ms", bench[int(enabled)], 3, True)

        return run_cycle(
            config,
            research_fetcher=kw_fetcher,
            proposal_provider=provider,
            benchmark_runner=benchmark if bench else None,
            now_utc=self.clock[0],
        )

    def advance_remote(self) -> None:
        (self.seed / "note.txt").write_text(f"{self.batches}-{self.clock[0].isoformat()}\n")
        git(self.seed, "add", "note.txt")
        git(self.seed, "commit", "-qm", "advance")
        git(self.seed, "push", "-q", "origin", "main")

    def branches(self) -> list[str]:
        return git(
            self.clone, "for-each-ref", "--format=%(refname:short)", "refs/heads/improvement"
        ).split()

    def store(self) -> ImprovementStore:
        return ImprovementStore(self.config.state_dir / "improvement.sqlite3")

    def assert_source_untouched(self) -> None:
        assert git(self.clone, "rev-parse", "--abbrev-ref", "HEAD") == "main"
        assert git(self.clone, "status", "--porcelain") == ""
        assert (self.clone / CONFIG_REL).read_text() == DISABLED_CONFIG
        assert git(self.remote, "for-each-ref", "--format=%(refname)") == "refs/heads/main"
        assert len(git(self.clone, "worktree", "list").splitlines()) == 1


@pytest.fixture
def world(tmp_path: Path, clock: list[datetime]) -> World:
    remote, seed, clone = tmp_path / "remote.git", tmp_path / "seed", tmp_path / "clone"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    git(seed, "config", "user.name", "Fixture")
    git(seed, "config", "user.email", "fixture@local.invalid")
    (seed / CONFIG_REL).parent.mkdir(parents=True)
    (seed / CONFIG_REL).write_text(DISABLED_CONFIG)
    git(seed, "add", "-A")
    git(seed, "commit", "-qm", "seed")
    git(seed, "remote", "add", "origin", str(remote))
    git(seed, "push", "-q", "origin", "main")
    git(tmp_path, "clone", "-q", str(remote), str(clone))
    config = CycleConfig(
        state_dir=tmp_path / "state",
        inbox_dir=tmp_path / "inbox",
        digest_dir=tmp_path / "digest",
        repo_clone=clone,
        test_command=PASSING,
        enable_public_research=False,
    )
    return World(tmp_path, remote, seed, clone, config, clock)


def test_passing_candidate_is_committed_on_isolated_branch(world: World) -> None:
    world.telemetry()
    result = world.cycle()
    assert (result.status, result.candidate_status) == ("ok", "tested")
    assert result.candidate_branch and result.candidate_sha
    assert world.branches() == [result.candidate_branch]
    assert git(world.clone, "diff", "--name-only", "main", result.candidate_branch) == CONFIG_REL
    updated = json.loads(git(world.clone, "show", f"{result.candidate_sha}:{CONFIG_REL}"))
    assert updated["profile_cache_enabled"] is True
    world.assert_source_untouched()
    with world.store() as store:
        (row,) = store.list_candidates()
    assert (row["state"], row["evidence_kind"]) == ("tested", "branch_test")
    assert (row["baseline_value"], row["candidate_value"], row["delta_pct"]) == (10.0, 1.0, -90.0)
    assert row["base_sha"] == git(world.clone, "rev-parse", "main")
    assert json.loads(row["changed_files_json"]) == [CONFIG_REL]
    assert result.candidate_branch in row["revert_cmd"]

    again = world.cycle()
    assert (again.batches_processed, again.events_inserted, again.runs_updated) == (0, 0, 0)
    assert again.candidate_status == "deduped_or_cooling"
    assert world.branches() == [result.candidate_branch]


@pytest.mark.parametrize(
    ("command", "bench", "status"),
    [
        (FAILING, (10.0, 1.0), "rejected_tests_failed"),
        (PASSING, (10.0, 10.0), "rejected_regression"),
        (PASSING, (10.0, 12.0), "rejected_regression"),
    ],
)
def test_bad_candidates_are_rejected_without_a_commit(
    world: World, command: tuple[str, ...], bench: tuple[float, float], status: str
) -> None:
    world.telemetry()
    result = world.cycle(test_command=command, bench=bench)
    assert (result.candidate_status, result.candidate_sha) == (status, None)
    assert world.branches() == []
    world.assert_source_untouched()
    with world.store() as store:
        assert store.list_candidates()[0]["state"] == "rejected"


@pytest.mark.parametrize(
    "edit",
    [
        ProposalEdit("mac/DeskAgent/ActionGate.swift", "a", "b"),
        ProposalEdit("src/deskagent/learning/promote.py", "a", "b"),
        ProposalEdit("src/deskagent/learning/../safety/x.py", "a", "b"),
        ProposalEdit("README.md", "a", "b"),
        ProposalEdit(CONFIG_REL, DISABLED_CONFIG, "x\n" * 200),
    ],
    ids=["approval-gate", "promotion", "traversal", "outside-allowlist", "oversized"],
)
def test_guardrails_reject_proposals(world: World, edit: ProposalEdit) -> None:
    def provider(request: ProposalInput, root: Path) -> ProposalOutput:
        return ProposalOutput(request.finding_id, "s", "r", "f", (edit,))

    world.telemetry()
    result = world.cycle(provider=provider)
    assert result.candidate_status == "rejected_guardrail"
    assert world.branches() == []
    world.assert_source_untouched()


def test_held_lock_skips_without_touching_anything(world: World) -> None:
    world.telemetry()
    pending = sorted(world.config.inbox_dir.rglob("*.json"))
    world.config.state_dir.mkdir()
    with (world.config.state_dir / "cycle.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        result = world.cycle()
    assert result.locked_out and result.status == "locked"
    assert not (world.config.state_dir / "improvement.sqlite3").exists()
    assert sorted(world.config.inbox_dir.rglob("*.json")) == pending
    assert world.branches() == []


def test_fetch_failure_still_ingests_and_writes_digest(world: World) -> None:
    world.telemetry()
    shutil.rmtree(world.remote)
    result = world.cycle()
    assert (result.fetch_status, result.candidate_status) == (
        "fetch_failed",
        "deferred_fetch_failed",
    )
    assert result.events_inserted == 12 and result.runs_updated == 3
    assert result.digest_path and Path(result.digest_path).is_file()
    assert world.branches() == []


def test_daily_cap(world: World) -> None:
    world.telemetry()
    assert world.cycle().candidate_status == "tested"
    world.advance_remote()
    assert world.cycle().candidate_status == "daily_cap_reached"
    assert len(world.branches()) == 1
    world.clock[0] += timedelta(days=1)
    assert world.cycle().candidate_status == "tested"


def test_cooldown_then_dedupe(world: World) -> None:
    world.telemetry()
    assert world.cycle(test_command=FAILING).candidate_status == "rejected_tests_failed"
    world.clock[0] += timedelta(days=1)
    world.advance_remote()
    assert world.cycle(cooldown_hours=48).candidate_status == "tested"

    with world.store() as store:
        store.conn.execute("DELETE FROM candidates WHERE state = 'tested'")
    # The rejected row still cools the finding for its first 24 hours only.
    world.clock[0] = NOW + timedelta(hours=23)
    world.advance_remote()
    assert world.cycle().candidate_status == "deduped_or_cooling"
    git(world.seed, "reset", "-q", "--hard", "HEAD~2")
    git(world.seed, "push", "-qf", "origin", "main")
    world.clock[0] = NOW + timedelta(days=5)
    assert world.cycle().candidate_status == "deduped_or_cooling"


def test_release_regression_and_rollback(world: World) -> None:
    release = "abcdef1"
    world.telemetry()
    world.cycle()
    with world.store() as store:
        (row,) = store.list_candidates()
        assert mark_candidate_released(store, candidate_id=row["id"], release_rev=release)
        assert not mark_candidate_released(store, candidate_id=row["id"], release_rev=release)
        (row,) = store.list_candidates()
        assert (row["state"], row["evidence_kind"]) == ("released", "deployed")

    # Branch-era observations never count as deployed evidence.
    assert world.cycle().regressed_candidates == 0
    world.telemetry(source_rev=release, duration_ms=900)
    assert world.cycle().regressed_candidates == 1
    with world.store() as store:
        (row,) = store.list_candidates()
        assert (row["state"], row["candidate_value"]) == ("regressed", 900.0)
        assert store.get_flag("disabled_features") == ["profile_cache"]
        rolled = rollback_candidate(store, candidate_id=row["id"])
        assert rolled["ok"] and rolled["revert_cmd"]
        assert store.list_candidates()[0]["state"] == "rolled_back"
        assert not rollback_candidate(store, candidate_id=999)["ok"]


@pytest.mark.parametrize("via", ["flag", "sentinel"])
def test_persistent_disable_and_enable(world: World, via: str) -> None:
    world.telemetry()
    with world.store() as store:
        if via == "flag":
            store.set_disabled(True)
        else:
            (world.config.state_dir / "DISABLED").write_text("off\n")
    result = world.cycle()
    assert result.disabled and result.status == "disabled"
    assert result.events_inserted == 0 and world.branches() == []
    with world.store() as store:
        store.set_disabled(False)
    assert world.cycle().candidate_status == "tested"


def test_research_gets_generic_terms_only_and_is_cached_weekly(world: World) -> None:
    queries: list[str] = []

    def fetch(query: str) -> list[dict[str, str]]:
        queries.append(query)
        return [{"title": "t", "url": "https://example.org/a", "date": "2027", "note": "n"}]

    def cycle() -> None:
        world.cycle(research_fetcher=fetch, enable_edits=False)

    world.telemetry()
    cycle()
    assert queries == ["computer use profile_lookup miss latency"]
    world.clock[0] += timedelta(days=6)
    cycle()
    assert len(queries) == 1
    world.clock[0] += timedelta(days=1)
    cycle()
    assert queries == [queries[0]] * 2


def test_candidate_without_any_gate_is_not_tested(world: World) -> None:
    world.telemetry()
    assert world.cycle(test_command=None, bench=None).candidate_status != "tested"


def test_disabled_feature_turns_the_reuse_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deskagent.learning import normalize

    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    (state_dir / "disabled_features.json").write_text('["profile_cache"]\n', encoding="utf-8")
    monkeypatch.setenv("DESKAGENT_IMPROVEMENT_STATE_DIR", str(state_dir))
    normalize.set_profile_cache_enabled(True)
    normalize.invalidate_profile_cache("manual")
    normalize.reset_profile_cache_stats()
    try:
        prof = normalize.load_reviewed_profile("orders.search")
        assert prof.get("id") == "orders"
        stats = normalize.profile_cache_stats()
        assert stats["enabled"] is False
        assert int(stats["bypassed"]) >= 1
    finally:
        monkeypatch.delenv("DESKAGENT_IMPROVEMENT_STATE_DIR", raising=False)
        normalize.set_profile_cache_enabled(True)
        normalize.invalidate_profile_cache("manual")
        normalize.reset_profile_cache_stats()


def test_crash_after_ingest_is_recovered_next_cycle(world: World) -> None:
    world.telemetry()
    with world.store() as store:
        store.ingest_inbox(world.config.inbox_dir)  # process dies before recompute
    assert world.cycle(enable_edits=False).runs_updated == 3
    with world.store() as store:
        assert recompute_affected_runs(store, ()) == 0
        assert store.get_summary_counts()["run_summaries"] == 3
