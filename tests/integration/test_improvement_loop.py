"""End-to-end improvement cycles against a temporary bare remote and dedicated clone."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from deskagent.improvement import digest, loop
from deskagent.improvement.analyzer import RankedIssue, recompute_affected_runs
from deskagent.improvement.loop import (
    BenchmarkResult,
    CycleConfig,
    CycleResult,
    ProposalEdit,
    ProposalInput,
    ProposalOutput,
    ProposalValidationError,
    check_candidate_paths,
    deterministic_front_window_launch_proposal,
    deterministic_profile_cache_proposal,
    evaluate_released_candidates,
    mark_candidate_released,
    rollback_candidate,
    run_cycle,
    run_trusted_functional_gate,
    run_trusted_offline_benchmark,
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
                {"event": "run_start", "at": 1.0, "origin": "user"},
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
    for created in range(1, 5):
        assert world.cycle().candidate_status == "tested"
        assert len(world.branches()) == created
        world.clock[0] += timedelta(minutes=1)  # gives advance_remote new content
        world.advance_remote()
    assert world.cycle().candidate_status == "daily_cap_reached"
    assert len(world.branches()) == 4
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


# --- FrontWindow proposal, trusted gates and offline benchmark -----------------

REPO = Path(__file__).resolve().parents[2]
BASE = "e09e272"
FRONT_REL = "mac/DeskAgent/FrontWindow.swift"
GUARD = "if visibleAtLaunch, isInFront(target) {"


def base_sha() -> str:
    found = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "-q", f"{BASE}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode != 0:
        pytest.skip(f"{BASE} is not in this checkout")
    return found.stdout.strip()


def base_front_window() -> str:
    return git(REPO, "show", f"{base_sha()}:{FRONT_REL}") + "\n"


def request(stage: str, flow: str) -> ProposalInput:
    return ProposalInput(
        finding_id="fnd_x",
        stage=stage,
        flow=flow,
        base_sha="abc",
        metric_name=f"{stage}.p50_ms",
        baseline_p50_ms=3900.0,
        sample_count=2,
        allowed_prefixes=loop.ALLOWED_EDIT_PREFIXES,
        max_files=3,
        max_diff_lines=120,
        code_location="x",
    )


def issue(stage: str, flow: str = "x") -> RankedIssue:
    return cast(RankedIssue, SimpleNamespace(stage=stage, flow=flow, p50_ms=1.0))


def tree(root: Path, rel: str, text: str) -> Path:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8")
    return root


def proposal_for(rel: str) -> ProposalOutput:
    return ProposalOutput("fnd_x", "s", "r", "f", (ProposalEdit(rel, "a", "b"),))


def patched_front_window(root: Path) -> str:
    original = base_front_window()
    tree(root, FRONT_REL, original)
    proposal = deterministic_front_window_launch_proposal(request("action", "launch_app"), root)
    assert proposal is not None
    for edit in proposal.edits:
        assert original.count(edit.old) == 1
        original = original.replace(edit.old, edit.new)
    return original


def test_front_window_proposal_inserts_the_fast_path_once(tmp_path: Path) -> None:
    flow = "launch_app"
    original = base_front_window()
    tree(tmp_path, FRONT_REL, original)
    proposal = deterministic_front_window_launch_proposal(request("action", flow), tmp_path)
    assert proposal is not None and proposal.feature_flag == "launch_front_check"
    patched = patched_front_window(tmp_path)
    block = f"        {GUARD}\n            complete(true)\n            return\n        }}\n"
    anchor = "        expectActivation(pid: pid, seconds: bringLimit + 3.0)\n"
    assert "Self.windowID(fromList: windowEntries, pid: pid, requireOnScreen: true)" in patched
    assert "visibleAtLaunch: visibleID == windowID" in patched
    assert patched.count(block + anchor) == 1

    tree(tmp_path, FRONT_REL, patched)
    assert deterministic_front_window_launch_proposal(request("action", flow), tmp_path) is None


@pytest.mark.parametrize(
    ("stage", "flow"),
    [
        ("scene_ready", "launch_app"),
        ("scene_cache", "bring_to_front"),
        ("action", "click"),
        ("action", "bring_to_front"),
    ],
)
def test_unrelated_issues_get_no_front_window_proposal(
    tmp_path: Path, stage: str, flow: str
) -> None:
    tree(tmp_path, FRONT_REL, base_front_window())
    assert deterministic_front_window_launch_proposal(request(stage, flow), tmp_path) is None


@pytest.mark.parametrize("stage", ["scene_cache", "scene_ready", "profile_lookup"])
def test_profile_cache_proposal_only_for_profile_lookup(tmp_path: Path, stage: str) -> None:
    tree(tmp_path, CONFIG_REL, DISABLED_CONFIG)
    proposal = deterministic_profile_cache_proposal(request(stage, "miss"), tmp_path)
    assert (proposal is not None) is (stage == "profile_lookup")


def test_gate_passes_safe_edits(tmp_path: Path) -> None:
    tree(tmp_path, FRONT_REL, patched_front_window(tmp_path))
    assert run_trusted_functional_gate(tmp_path, proposal_for(FRONT_REL)) == (True, "ok")
    tree(tmp_path, CONFIG_REL, DISABLED_CONFIG)
    assert run_trusted_functional_gate(tmp_path, proposal_for(CONFIG_REL)) == (True, "ok")


def in_raise(source: str, old: str, new: str) -> str:
    head, tail = source.split("private func raiseForLaunch(", 1)
    assert old in tail
    return head + "private func raiseForLaunch(" + tail.replace(old, new, 1)


def in_is_in_front(source: str, token: str) -> str:
    head, tail = source.split("func isInFront(_ target: ResolvedTarget) -> Bool", 1)
    body, rest = tail.split("private static func targetKey", 1)
    assert token in body
    return (
        head
        + "func isInFront(_ target: ResolvedTarget) -> Bool"
        + body.replace(token, "removed")
        + "private static func targetKey"
        + rest
    )


def test_gate_rejects_unpatched_front_window(tmp_path: Path) -> None:
    tree(tmp_path, FRONT_REL, base_front_window())
    ok, reason = run_trusted_functional_gate(tmp_path, proposal_for(FRONT_REL))
    assert (ok, reason) == (False, "missing_is_in_front_fast_path")


@pytest.mark.parametrize("token", ["raiser.bringToFront(", "pollForFront("])
def test_gate_rejects_a_missing_fallback(tmp_path: Path, token: str) -> None:
    broken = in_raise(patched_front_window(tmp_path), token, "removed(")
    tree(tmp_path, FRONT_REL, broken)
    assert not run_trusted_functional_gate(tmp_path, proposal_for(FRONT_REL))[0]


@pytest.mark.parametrize(
    "token", ["frontmostPid()", "isOnScreen", "confirmedSheets", "sameDisplay"]
)
def test_gate_rejects_a_missing_safety_check(tmp_path: Path, token: str) -> None:
    tree(tmp_path, FRONT_REL, in_is_in_front(patched_front_window(tmp_path), token))
    ok, reason = run_trusted_functional_gate(tmp_path, proposal_for(FRONT_REL))
    assert (ok, reason) == (False, f"missing_in_front_invariant:{token}")


@pytest.mark.parametrize(
    "decoy",
    [
        "// if visibleAtLaunch, isInFront(target) { complete(true); return }",
        "/* if visibleAtLaunch, isInFront(target) { complete(true); return } */",
        'log("if visibleAtLaunch, isInFront(target) { complete(true); return }")',
    ],
    ids=["line-comment", "block-comment", "string"],
)
def test_gate_ignores_a_hidden_fast_path(tmp_path: Path, decoy: str) -> None:
    anchor = "        expectActivation(pid: pid, seconds: bringLimit + 3.0)"
    tree(tmp_path, FRONT_REL, in_raise(base_front_window(), anchor, f"        {decoy}\n{anchor}"))
    ok, reason = run_trusted_functional_gate(tmp_path, proposal_for(FRONT_REL))
    assert (ok, reason) == (False, "missing_is_in_front_fast_path")
    assert run_trusted_offline_benchmark(tmp_path, issue("action", "launch_app")).value == 1.0


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("raiser.bringToFront(", "skip( /* raiser.bringToFront( */ "),
        ("pollForFront(", "skip( /* pollForFront( */ "),
        (
            "            complete(true)\n            return\n",
            "            // complete(true) return\n",
        ),
    ],
    ids=["raise-commented", "poll-commented", "guard-body-commented"],
)
def test_gate_rejects_commented_out_code(tmp_path: Path, old: str, new: str) -> None:
    broken = in_raise(patched_front_window(tmp_path), old, new)
    tree(tmp_path, FRONT_REL, broken)
    assert not run_trusted_functional_gate(tmp_path, proposal_for(FRONT_REL))[0]


@pytest.mark.parametrize(
    "change",
    [
        {"profile_cache_ttl_s": 0},
        {"profile_cache_max_entries": 9999},
        {"profile_cache_enabled": "yes"},
    ],
)
def test_gate_rejects_unsafe_cache_config(tmp_path: Path, change: dict[str, Any]) -> None:
    tree(tmp_path, CONFIG_REL, json.dumps(json.loads(DISABLED_CONFIG) | change))
    assert not run_trusted_functional_gate(tmp_path, proposal_for(CONFIG_REL))[0]


def test_gate_rejects_allowlisted_paths_without_a_gate(tmp_path: Path) -> None:
    rel = "src/deskagent/learning/other.py"
    tree(tmp_path, rel, "raise SystemExit('never executed')\n")
    assert run_trusted_functional_gate(tmp_path, proposal_for(rel)) == (
        False,
        f"no_trusted_gate_for:{rel}",
    )


def test_offline_benchmark_values(tmp_path: Path) -> None:
    launch = issue("action", "launch_app")
    patched = patched_front_window(tmp_path)
    before = run_trusted_offline_benchmark(tmp_path, launch)
    tree(tmp_path, FRONT_REL, patched)
    after = run_trusted_offline_benchmark(tmp_path, launch)
    assert before.metric_name == after.metric_name == "action.launch_app.bring_calls_per_launch"
    assert (before.value, before.sample_count, before.ok) == (1.0, 8, True)
    assert (after.value, after.sample_count, after.ok) == (0.5, 8, True)

    lookup = issue("profile_lookup", "miss")
    tree(tmp_path, CONFIG_REL, DISABLED_CONFIG)
    off = run_trusted_offline_benchmark(tmp_path, lookup)
    tree(tmp_path, CONFIG_REL, DISABLED_CONFIG.replace("false", "true"))
    on = run_trusted_offline_benchmark(tmp_path, lookup)
    assert off.metric_name == on.metric_name == "profile_lookup.disk_reads_per_lookup"
    assert (off.value, off.sample_count, off.ok) == (1.0, 16, True)
    # Three distinct families in sixteen lookups: 3 / 16.
    assert (on.value, on.sample_count, on.ok) == (0.1875, 16, True)

    for stage, flow in (("action", "click"), ("verify_wait", "poll"), ("scene_ready", "x")):
        assert not run_trusted_offline_benchmark(tmp_path, issue(stage, flow)).ok


# --- CLI end to end on the real base commit -------------------------------------


def launch_events(*, slow_wait: bool = False) -> list[list[dict[str, Any]]]:
    runs = []
    for n, launch_s in enumerate((3.9, 3.998)):
        events: list[dict[str, Any]] = [
            {"event": "run_start", "at": 1.0, "origin": "user"},
            {"event": "action_start", "at": 2.0, "id": "l", "tool": "launch_app"},
            {
                "event": "action_end",
                "at": 2.0 + launch_s,
                "id": "l",
                "tool": "launch_app",
                "ok": True,
            },
            {"event": "action_start", "at": 7.0, "id": "b", "tool": "bring_to_front"},
            {"event": "action_end", "at": 7.1, "id": "b", "tool": "bring_to_front", "ok": False},
            {"event": "result", "at": 7.2 + n / 100, "ok": False},
        ]
        if slow_wait:
            events.insert(1, {"event": "change_verified", "at": 1.5})
            events.insert(1, {"event": "verify_wait", "at": 1.2, "duration_ms": 60_000, "ok": True})
        runs.append(events)
    return runs


def send_runs(root: Path, inbox: Path, runs: list[list[dict[str, Any]]]) -> None:
    source = root / "runlogs"
    source.mkdir()
    for n, events in enumerate(runs):
        (source / f"run{n}.jsonl").write_text(
            "".join(json.dumps({"run": f"run{n}", **e}) + "\n" for e in events)
        )
    result = run_sender_once(
        SenderConfig(host="bmbp", runs_dir=source, state_dir=root / "sender-state", inbox_dir=inbox)
    )
    assert result.ok and result.new_events == sum(len(r) for r in runs)


@pytest.fixture
def cli_world(tmp_path: Path) -> tuple[Path, Path, str]:
    sha = base_sha()
    remote, clone, state = tmp_path / "remote.git", tmp_path / "clone", tmp_path / "state"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(REPO, "push", "-q", str(remote), f"{sha}:refs/heads/main")
    git(tmp_path, "clone", "-q", str(remote), str(clone))

    source = tmp_path / "runlogs"
    source.mkdir()
    for n, events in enumerate(launch_events()):
        (source / f"run{n}.jsonl").write_text(
            "".join(json.dumps({"run": f"run{n}", **e}) + "\n" for e in events)
        )
    sent = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "improvement_sender.py"),
            "--host",
            "bmbp",
            "--mode",
            "file",
            "--runs-dir",
            str(source),
            "--state-dir",
            str(tmp_path / "sender"),
            "--inbox-dir",
            str(state / "inbox"),
        ],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert sent.returncode == 0, sent.stderr
    return clone, state, sha


def cli_cycle(clone: Path, state: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "deskagent.improvement.cli",
            "--state-dir",
            str(state),
            "--json",
            "cycle",
            "--repo-clone",
            str(clone),
            "--no-research",
        ],
        capture_output=True,
        text=True,
        env=os.environ | {"PYTHONPATH": str(REPO / "src")},
        cwd=state.parent,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    result: dict[str, Any] = json.loads(proc.stdout)
    return result


def candidate_rows(state: Path) -> list[dict[str, Any]]:
    with ImprovementStore(state / "improvement.sqlite3") as store:
        return store.list_candidates()


def improvement_branches(clone: Path) -> list[str]:
    return git(clone, "for-each-ref", "--format=%(refname)", "refs/heads/improvement").split()


def test_cli_cycle_tests_a_front_window_candidate(cli_world: tuple[Path, Path, str]) -> None:
    clone, state, sha = cli_world
    result = cli_cycle(clone, state)
    assert result["candidate_status"] == "tested"
    (row,) = [r for r in candidate_rows(state) if r["state"] == "tested"]
    assert json.loads(row["changed_files_json"]) == [FRONT_REL]
    expected = {
        "base_sha": sha,
        "baseline_host": "bmbp",
        "baseline_stage": "action",
        "baseline_flow": "launch_app",
        "baseline_live_p50_ms": 3900.0,
        "baseline_value": 1.0,
        "candidate_value": 0.5,
        "delta_pct": -50.0,
        "evidence_kind": "branch_test",
        "notes": "launch_front_check",
    }
    assert {k: row[k] for k in expected} == expected

    diff = git(clone, "diff", "-U1", sha, result["candidate_sha"]).splitlines()
    added = [line[1:] for line in diff if line.startswith("+") and not line.startswith("+++")]
    removed = [line for line in diff if line.startswith("-") and not line.startswith("---")]
    assert [line.strip() for line in added[-4:]] == [GUARD, "complete(true)", "return", "}"]
    assert len(added) == 8 and len(removed) == 2
    assert "requireOnScreen: true" in added[0]
    assert "visibleAtLaunch: visibleID == windowID" in added[2]
    after = diff[max(i for i, line in enumerate(diff) if line.startswith("+")) + 1]
    assert after.strip() == "expectActivation(pid: pid, seconds: bringLimit + 3.0)"
    assert git(clone, "rev-parse", "HEAD") == sha
    assert git(clone, "status", "--porcelain") == ""


def age_candidates(state: Path) -> None:
    yesterday = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with ImprovementStore(state / "improvement.sqlite3") as store:
        store.conn.execute("UPDATE candidates SET created_at = ?", (yesterday,))


def test_cli_next_day_makes_no_duplicate_patch(cli_world: tuple[Path, Path, str]) -> None:
    clone, state, _ = cli_world
    assert cli_cycle(clone, state)["candidate_status"] == "tested"
    age_candidates(state)
    again = cli_cycle(clone, state)
    assert again["candidate_branch"] is None
    assert len(improvement_branches(clone)) == 1
    assert len([r for r in candidate_rows(state) if r["state"] == "tested"]) == 1


def test_cli_next_day_reports_deduped(cli_world: tuple[Path, Path, str]) -> None:
    clone, state, _ = cli_world
    cli_cycle(clone, state)
    age_candidates(state)
    assert cli_cycle(clone, state)["candidate_status"] == "deduped_or_cooling"


def test_rolled_back_patch_is_not_recreated(cli_world: tuple[Path, Path, str]) -> None:
    clone, state, _ = cli_world
    cli_cycle(clone, state)
    with ImprovementStore(state / "improvement.sqlite3") as store:
        (row,) = [r for r in store.list_candidates() if r["state"] == "tested"]
        rollback_candidate(store, candidate_id=row["id"])
    age_candidates(state)
    assert cli_cycle(clone, state)["candidate_status"] != "tested"


def test_library_cycle_without_gates_fails_closed(world: World) -> None:
    world.telemetry()
    result = run_cycle(
        replace(world.config, test_command=None),
        benchmark_runner=None,
        functional_gate=None,
        now_utc=world.clock[0],
    )
    assert result.candidate_status == "skipped_no_verification_gate"
    assert world.branches() == []


# --- multi-issue iteration --------------------------------------------------------


def trusted_cycle(world: World, **changes: Any) -> CycleResult:
    return run_cycle(
        replace(world.config, test_command=None, **changes),
        functional_gate=run_trusted_functional_gate,
        benchmark_runner=run_trusted_offline_benchmark,
        now_utc=world.clock[0],
    )


def add_front_window(world: World) -> None:
    (world.seed / FRONT_REL).parent.mkdir(parents=True)
    (world.seed / FRONT_REL).write_text(base_front_window())
    git(world.seed, "add", FRONT_REL)
    git(world.seed, "commit", "-qm", "front window")
    git(world.seed, "push", "-q", "origin", "main")


def test_issue_without_a_proposal_is_skipped(world: World) -> None:
    add_front_window(world)
    send_runs(world.root, world.config.inbox_dir, launch_events(slow_wait=True))
    result = trusted_cycle(world)
    assert result.candidate_status == "tested"
    digest_issues = json.loads(Path(str(result.evidence_path)).read_text())["issues"]
    assert digest_issues[0]["stage"] == "verify_wait"
    with world.store() as store:
        (row,) = store.list_candidates()
    assert (row["baseline_stage"], row["baseline_flow"]) == ("action", "launch_app")


@pytest.mark.parametrize(("cap", "status"), [(2, "tested"), (1, "daily_cap_reached")])
def test_deduped_top_issue_moves_on_within_the_cap(world: World, cap: int, status: str) -> None:
    add_front_window(world)
    send_runs(world.root, world.config.inbox_dir, launch_events())
    world.telemetry(duration_ms=60_000)  # profile_lookup now outranks launch_app
    assert trusted_cycle(world, max_candidates_per_day=cap).candidate_status == "tested"
    second = trusted_cycle(world, max_candidates_per_day=cap)
    assert second.candidate_status == status
    assert len(world.branches()) == (2 if status == "tested" else 1)
    if status == "tested":
        with world.store() as store:
            flags = [r["notes"] for r in store.list_candidates()]
        assert flags == ["launch_front_check", "profile_cache"]


# --- strict deployed comparison and migration ---------------------------------------

RELEASE = "abcdef1"


def released_candidate(store: ImprovementStore, **override: Any) -> None:
    row: dict[str, Any] = {
        "dedupe_key": "k",
        "finding_id": "fnd_x",
        "state": "released",
        "base_sha": "abc",
        "metric_name": "action.launch_app.bring_calls_per_launch",
        "baseline_value": 10.0,
        "release_rev": RELEASE,
        "baseline_host": "bmbp",
        "baseline_stage": "action",
        "baseline_flow": "launch_app",
        "baseline_warm_class": "warm",
        "baseline_live_p50_ms": 500.0,
        "notes": "launch_front_check",
        "created_at": "now",
        "updated_at": "now",
    } | override
    store.conn.execute(
        f"INSERT INTO candidates({','.join(row)}) VALUES({','.join('?' * len(row))})",
        tuple(row.values()),
    )


def observed(store: ImprovementStore, p50: float, **override: str) -> None:
    key = {"host": "bmbp", "stage": "action", "flow": "launch_app", "warm_class": "warm"}
    key |= override
    store.conn.execute(
        "INSERT INTO time_buckets(day_bucket, host, source_rev, warm_class, stage, flow, count,"
        " sum_ms, max_ms, timeout_count, incomplete_count, retry_count, error_counts_json,"
        " samples_json, updated_at) VALUES('2027-01-01',?,?,?,?,?,2,?,?,0,0,0,'{}',?,'now')",
        (
            key["host"],
            RELEASE,
            key["warm_class"],
            key["stage"],
            key["flow"],
            p50 * 2,
            p50,
            json.dumps([p50, p50]),
        ),
    )


@pytest.mark.parametrize(
    "mismatch",
    [{"host": "mini2"}, {"flow": "bring_to_front"}, {"warm_class": "cold"}, {"stage": "grounding"}],
)
def test_mismatched_observations_are_not_evaluated(
    tmp_path: Path, mismatch: dict[str, str]
) -> None:
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        released_candidate(store)
        observed(store, 9000.0, **mismatch)
        assert evaluate_released_candidates(store) == 0
        (row,) = store.list_candidates()
        assert (row["state"], row["candidate_value"]) == ("released", None)


@pytest.mark.parametrize(
    "missing",
    [
        {"release_rev": ""},
        {"baseline_host": None},
        {"baseline_stage": ""},
        {"baseline_flow": None},
        {"baseline_warm_class": ""},
        {"baseline_live_p50_ms": None},
        {"baseline_live_p50_ms": 0.0},
    ],
)
def test_incomplete_baseline_is_not_evaluated(tmp_path: Path, missing: dict[str, Any]) -> None:
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        released_candidate(store, **missing)
        observed(store, 9000.0)
        assert evaluate_released_candidates(store) == 0
        assert store.list_candidates()[0]["state"] == "released"


@pytest.mark.parametrize(("p50", "regressed"), [(480.0, 0), (600.0, 1)])
def test_deployed_p50_is_compared_with_the_live_baseline(
    tmp_path: Path, p50: float, regressed: int
) -> None:
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        released_candidate(store)
        observed(store, p50)
        assert evaluate_released_candidates(store) == regressed
        assert store.list_candidates()[0]["state"] == ("regressed" if regressed else "released")
    flags = tmp_path / "db" / "disabled_features.json"
    assert flags.exists() is bool(regressed)
    if regressed:
        assert json.loads(flags.read_text()) == ["launch_front_check"]


def test_old_candidates_table_is_migrated_in_place(tmp_path: Path) -> None:
    path = tmp_path / "db" / "s.sqlite3"
    columns = ("host", "stage", "flow", "warm_class", "live_p50_ms")
    added = {f"baseline_{name}" for name in columns}
    with ImprovementStore(path) as store:
        released_candidate(store)
        for column in added:
            store.conn.execute(f"ALTER TABLE candidates DROP COLUMN {column}")
    with ImprovementStore(path) as store:
        (row,) = store.list_candidates()
    assert (row["dedupe_key"], row["state"], row["baseline_value"]) == ("k", "released", 10.0)
    assert added <= set(row) and all(row[c] is None for c in added)


def test_scene_cache_events_are_aggregated(world: World) -> None:
    seen = (("miss", "absent", 0), ("hit", "read_only_hit", 1), ("hit", "coalesced", 1))
    events: list[dict[str, Any]] = [{"event": "run_start", "at": 1.0, "origin": "user"}]
    events += [
        {
            "event": "cache_event",
            "at": 2.0,
            "tool": "scene_cache",
            "cache_outcome": outcome,
            "reason": reason,
            "duration_ms": 1.0,
            "work_avoided": avoided,
        }
        for outcome, reason, avoided in (*seen, ("invalidation", "focus_change", 0))
    ]
    send_runs(world.root, world.config.inbox_dir, [events])
    with world.store() as store:
        result = store.ingest_inbox(world.config.inbox_dir)
        recompute_affected_runs(store, result.affected_runs)
        assert digest.build_evidence_payload(store)["cache"] == {
            "hits": 2,
            "misses": 1,
            "invalidations": 1,
            "work_avoided": 2,
        }


# --- release, rollback, worktree and path safeguards --------------------------------


def _tested_candidate(world: World) -> int:
    world.telemetry()
    assert world.cycle().candidate_status == "tested"
    with world.store() as store:
        (row,) = store.list_candidates()
    return int(row["id"])


@pytest.mark.parametrize(
    "release_rev", ["unknown", "", "abcdef1-dirty", "zzzzzzz", "main", "abc123", "a" * 41]
)
def test_unidentified_release_revisions_are_refused(world: World, release_rev: str) -> None:
    candidate_id = _tested_candidate(world)
    with world.store() as store:
        assert not mark_candidate_released(
            store, candidate_id=candidate_id, release_rev=release_rev
        )
        (row,) = store.list_candidates()
    assert (row["state"], row["evidence_kind"], row["release_rev"]) == (
        "tested",
        "branch_test",
        None,
    )


def test_release_replaces_synthetic_numbers_with_the_live_baseline(world: World) -> None:
    candidate_id = _tested_candidate(world)
    with world.store() as store:
        (branch,) = store.list_candidates()
        assert mark_candidate_released(store, candidate_id=candidate_id, release_rev="abcdef1")
        (row,) = store.list_candidates()
        saved = store.get_flag(f"branch_evidence_{candidate_id}", {})
        assert saved["metric_name"] == branch["metric_name"]
        assert saved["delta_pct"] == branch["delta_pct"]
        assert row["sample_count"] == 0
    assert row["metric_name"] == f"{row['baseline_stage']}.p50_ms"
    assert row["baseline_value"] == row["baseline_live_p50_ms"] == 500.0
    assert (row["candidate_value"], row["delta_pct"]) == (None, None)

    # Still empty until a matching deployed observation arrives.
    world.cycle(enable_edits=False)
    with world.store() as store:
        (row,) = store.list_candidates()
    assert (row["candidate_value"], row["delta_pct"]) == (None, None)
    world.telemetry(source_rev="abcdef1", duration_ms=400)
    world.cycle(enable_edits=False)
    with world.store() as store:
        (row,) = store.list_candidates()
    assert (row["candidate_value"], row["delta_pct"]) == (400.0, -20.0)


@pytest.mark.parametrize("via", ["rollback", "regression"])
def test_disabled_feature_stays_disabled_on_a_new_base(world: World, via: str) -> None:
    candidate_id = _tested_candidate(world)
    with world.store() as store:
        if via == "rollback":
            assert rollback_candidate(store, candidate_id=candidate_id)["ok"]
        else:
            assert mark_candidate_released(store, candidate_id=candidate_id, release_rev="abcdef1")
    if via == "regression":
        world.telemetry(source_rev="abcdef1", duration_ms=900)
        assert world.cycle(enable_edits=False).regressed_candidates == 1
    branches = world.branches()

    world.clock[0] += timedelta(days=2)
    world.advance_remote()
    result = world.cycle()
    assert result.candidate_status != "tested" and result.candidate_sha is None
    assert world.branches() == branches
    with world.store() as store:
        assert store.get_flag("disabled_features") == ["profile_cache"]
        assert len(store.list_candidates()) == 1


def test_existing_worktree_directory_is_left_alone(world: World) -> None:
    world.telemetry()
    evidence = world.cycle(enable_edits=False).evidence_path
    finding = json.loads(Path(str(evidence)).read_text())["issues"][0]["finding_id"]
    base = git(world.clone, "rev-parse", "main")
    key = hashlib.sha256(f"{finding}|{base}".encode()).hexdigest()[:8]
    marker = world.config.state_dir / "worktrees" / f"wt-{key}" / "marker"
    marker.parent.mkdir(parents=True)
    marker.write_text("keep")

    result = world.cycle()
    assert result.candidate_status == "worktree_exists"
    assert result.candidate_sha is None
    assert marker.read_text() == "keep"
    assert [p.name for p in marker.parent.iterdir()] == ["marker"]
    assert world.branches() == []


@pytest.mark.parametrize(
    "path",
    [
        "mac/DeskAgent/FrontWindow.swift.bak",
        "mac/DeskAgent/FrontWindow.swiftx",
        "mac/DeskAgent/FrontWindow.swift/extra.py",
        "mac/DeskAgent/SceneReader.swift.orig",
        "src/deskagent/improvement/cache.pyc",
        "src/deskagent/improvement/cache_config.json.bak",
    ],
)
def test_allowlisted_files_do_not_admit_suffixes(path: str) -> None:
    with pytest.raises(ProposalValidationError):
        check_candidate_paths(path)


def test_allowlisted_files_and_directory_are_still_accepted() -> None:
    for path in (FRONT_REL, CONFIG_REL, "src/deskagent/learning/normalize.py"):
        assert check_candidate_paths(path) == path


@pytest.mark.parametrize("release_rev", ["unknown", "zzzzzzz", "abcdef1-dirty", "main"])
def test_evaluator_skips_unidentified_release_revisions(tmp_path: Path, release_rev: str) -> None:
    with ImprovementStore(tmp_path / "db" / "s.sqlite3") as store:
        released_candidate(store, release_rev=release_rev)
        observed(store, 9000.0)
        store.conn.execute("UPDATE time_buckets SET source_rev = ?", (release_rev,))
        assert evaluate_released_candidates(store) == 0
        (row,) = store.list_candidates()
    assert (row["state"], row["candidate_value"]) == ("released", None)


@pytest.mark.parametrize(
    "change", [{"metric_name": "seconds"}, {"sample_count": 1}, {"value": float("nan")}]
)
def test_incomparable_benchmarks_cannot_pass(world: World, change: dict[str, Any]) -> None:
    world.telemetry()
    before = BenchmarkResult("milliseconds", 500, 3, True)
    after = replace(BenchmarkResult("milliseconds", 400, 3, True), **change)
    results = iter((before, after))
    result = run_cycle(
        world.config, benchmark_runner=lambda *_: next(results), now_utc=world.clock[0]
    )
    assert result.candidate_status == "rejected_incomparable"
    assert not world.branches()
    world.assert_source_untouched()


def test_timeout_discards_candidate(world: World) -> None:
    world.telemetry()
    result = world.cycle(
        test_timeout_s=0.05, test_command=(sys.executable, "-c", "while True: pass")
    )
    assert result.candidate_status == "rejected_tests_timeout"
    assert not world.branches()
    world.assert_source_untouched()


def test_git_fetch_timeout_preserves_ingestion(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.telemetry()

    def timeout(*args: Any, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired("git fetch", 30)

    monkeypatch.setattr(loop, "_git", timeout)
    result = world.cycle()
    assert result.candidate_status == "deferred_fetch_failed"
    assert result.events_inserted == 12
    assert result.digest_path and Path(result.digest_path).is_file()


def test_cache_config_symlink_is_ineligible(tmp_path: Path) -> None:
    actual = tmp_path / "other.json"
    actual.write_text(DISABLED_CONFIG)
    link = tmp_path / CONFIG_REL
    link.parent.mkdir(parents=True)
    link.symlink_to(actual)
    assert deterministic_profile_cache_proposal(request("profile_lookup", "miss"), tmp_path) is None
    assert not run_trusted_functional_gate(tmp_path, proposal_for(CONFIG_REL))[0]


@pytest.mark.parametrize(
    "old", ["requireOnScreen: true", "visibleID == windowID", "visibleAtLaunch, isInFront(target)"]
)
def test_delayed_window_must_keep_the_raise_fallback(tmp_path: Path, old: str) -> None:
    patched = patched_front_window(tmp_path)
    start = patched.index("let visibleID = Self.windowID")
    assert old in patched[start:]
    broken = patched[:start] + patched[start:].replace(old, "true", 1)
    tree(tmp_path, FRONT_REL, broken)
    assert not run_trusted_functional_gate(tmp_path, proposal_for(FRONT_REL))[0]


def _enable_request(world: World) -> Path:
    state = world.config.state_dir
    state.mkdir(exist_ok=True)
    config = state / "handoff.json"
    config.write_text(json.dumps({"url": "https://hooks.example.invalid/secret"}))
    config.chmod(0o600)
    return state / "requests"


def test_only_send_opaque_request_after_local_improvement(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock

    transport = MagicMock()
    transport.return_value.getresponse.return_value.status = 202
    monkeypatch.setattr("http.client.HTTPSConnection", transport)
    target = _enable_request(world)
    world.cycle()
    transport.assert_not_called()
    world.telemetry()
    result = world.cycle()
    assert "improvement_request_sent" in result.notes
    world.cycle()
    transport.assert_called_once()
    call = transport.return_value.request.call_args
    payload = json.loads(call.args[2])
    assert set(payload) == {"event", "request_id"}
    rid = payload["request_id"]
    assert call.args[3]["Idempotency-Key"] == rid
    assert (target / f"{rid}.sent").exists()
    assert (
        json.loads((target / f"{rid}.json").read_bytes())["candidate_sha"] == result.candidate_sha
    )
    assert "secret" not in str(result.to_dict())


@pytest.mark.parametrize("mode", ["off", "pause", "dirty", "failed", "capped", "offline"])
def test_no_traycer_on_routine_or_ineligible_cycles(
    world: World, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from unittest.mock import MagicMock

    from deskagent.improvement import handoff

    post = MagicMock()
    monkeypatch.setattr(handoff, "_post", post)
    if mode != "off":
        _enable_request(world)
    if mode == "pause":
        (world.config.state_dir / "PAUSE_EDITS").touch()
    world.telemetry(source_rev="aabbccd-dirty" if mode == "dirty" else "unknown")
    world.cycle(
        max_candidates_per_day=int(mode != "capped"),
        fetch_remote=mode != "offline",
        bench=(10, 15 if mode == "failed" else 1),
    )
    post.assert_not_called()


def test_request_failure_bounded_and_does_not_break_cycle(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import MagicMock

    from deskagent.improvement import handoff

    post = MagicMock(side_effect=TimeoutError("private-url"))
    monkeypatch.setattr(handoff, "_post", post)
    _enable_request(world)
    world.telemetry()
    for _ in range(5):
        res = world.cycle()
        assert res.status == "ok" and "private-url" not in str(res)
    assert post.call_count == 3
    assert len(world.branches()) == 1


@pytest.mark.parametrize("code,expected", [(202, True), (302, False), (401, False)])
def test_conditional_webhook_for_unhandled_repeat_issue(
    world: World, monkeypatch: pytest.MonkeyPatch, code: int, expected: bool
) -> None:
    from unittest.mock import MagicMock

    transport = MagicMock()
    transport.return_value.getresponse.return_value.status = code
    monkeypatch.setattr("http.client.HTTPSConnection", transport)
    _enable_request(world)
    world.telemetry(source_rev="abcdeff")
    world.cycle(provider=lambda *_: None)
    transport.assert_not_called()
    world.telemetry(source_rev="abcdeff")
    result = world.cycle(provider=lambda *_: None)
    assert ("improvement_request_sent" in result.notes) == expected
    transport.assert_called_once()
    assert result.candidate_status == "no_proposal"
    assert not world.branches()


def test_orphan_candidate_worktree_and_branch_cleaned_but_request_branch_kept(
    world: World,
) -> None:
    world.telemetry()
    evidence = world.cycle(enable_edits=False).evidence_path
    finding = json.loads(Path(str(evidence)).read_text())["issues"][0]["finding_id"]
    base = git(world.clone, "rev-parse", "main")
    short = hashlib.sha256(f"{finding}|{base}".encode()).hexdigest()[:8]
    orphan_branch = f"improvement/{world.clock[0].strftime('%Y%m%d')}-{short}"
    orphan_wt = world.config.state_dir / "worktrees" / f"wt-{short}"
    orphan_wt.parent.mkdir(parents=True, exist_ok=True)
    git(world.clone, "worktree", "add", "-q", "-b", orphan_branch, str(orphan_wt), base)

    # Create an unmerged code-request branch that must never be touched.
    req_branch = f"improvement/req-{'a' * 24}"
    git(world.clone, "branch", req_branch, base)

    result = world.cycle()
    assert result.candidate_status == "tested"
    assert not orphan_wt.exists()
    assert req_branch in world.branches()


def test_blocked_first_finding_continues_to_next_finding(world: World) -> None:
    from deskagent.improvement.loop import ProposalEdit, ProposalOutput

    # Seed two distinct findings via send_runs (profile_lookup and slow action).
    runs: list[list[dict[str, Any]]] = [
        [
            {"event": "run_start", "at": 1.0, "origin": "user"},
            {
                "event": "cache_event",
                "at": 1.1,
                "tool": "profile_lookup",
                "cache_outcome": "miss",
                "duration_ms": 900,
            },
            {"event": "action_start", "at": 2.0, "id": "c", "tool": "click"},
            {"event": "action_end", "at": 2.4, "id": "c", "tool": "click", "ok": True},
            {"event": "change_verified", "at": 2.5},
            {"event": "result", "at": 2.6, "ok": True},
        ]
        for _ in range(3)
    ]
    send_runs(world.root, world.config.inbox_dir, runs)
    evidence = world.cycle(enable_edits=False).evidence_path
    issues = json.loads(Path(str(evidence)).read_text())["issues"]
    assert len(issues) >= 2
    first = issues[0]
    base = git(world.clone, "rev-parse", "main")
    short = hashlib.sha256(f"{first['finding_id']}|{base}".encode()).hexdigest()[:8]
    # Plain non-git directory blocks only the first finding.
    blocker = world.config.state_dir / "worktrees" / f"wt-{short}" / "marker"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("keep")

    def provider(proposal_in: ProposalInput, _wt: Path) -> ProposalOutput:
        return ProposalOutput(
            finding_id=proposal_in.finding_id,
            summary="Enable profile cache",
            rationale="Blocked first finding should fall through.",
            feature_flag="profile_cache",
            edits=(
                ProposalEdit(
                    path=CONFIG_REL,
                    old=DISABLED_CONFIG,
                    new=DISABLED_CONFIG.replace("false", "true"),
                ),
            ),
        )

    result = world.cycle(provider=provider)
    assert result.candidate_status == "tested"
    assert result.candidate_sha is not None
    assert blocker.read_text() == "keep"


def test_digest_failure_does_not_stop_publish(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from deskagent.improvement import loop
    from deskagent.improvement.publish import CiCheckResult

    world.telemetry()

    def boom(*args: object, **kwargs: object) -> tuple[Path, Path]:
        raise ValueError("refusing to emit sensitive string in digest")

    def benchmark(worktree: Path, issue: RankedIssue) -> BenchmarkResult:
        enabled = json.loads((worktree / CONFIG_REL).read_text())["profile_cache_enabled"]
        return BenchmarkResult(f"{issue.stage}.p50_ms", (10.0, 1.0)[int(enabled)], 3, True)

    monkeypatch.setattr(loop, "write_digest_artifacts", boom)
    result = run_cycle(
        replace(world.config, enable_publish=True),
        benchmark_runner=benchmark,
        ci_reader=lambda _sha: CiCheckResult("success", "ok"),
        now_utc=world.clock[0],
    )
    assert result.status == "ok"
    assert "digest_write_failed" in result.notes
    assert result.publish_status == "pushed"
    assert result.digest_path is None
    assert result.evidence_path is None
