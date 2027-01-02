"""SI-2 publish pipeline: CI gate, fast-forward merge, release branch and revert.

Every remote is a local bare repository and every CI answer comes from a fake
``CiReader``; nothing here talks to GitHub.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from deskagent.improvement import cli, digest, publish
from deskagent.improvement.analyzer import rank_issues
from deskagent.improvement.loop import CycleResult, mark_candidate_released, run_cycle
from deskagent.improvement.publish import (
    REQUIRED_CI_CHECKS,
    CiCheckResult,
    PublishResult,
    advance_release_branch,
    enqueue_candidate,
    evaluate_check_runs,
    evaluate_workflow_jobs,
    make_gh_ci_reader,
    make_gh_ci_rerunner,
    select_latest_ci_workflow_run,
    step_publish_pipeline,
)

from .test_improvement_loop import (
    CONFIG_REL,
    DISABLED_CONFIG,
    World,
    clock,
    git,
    isolated_git,
    send_runs,
    world,
)

__all__ = ["clock", "isolated_git", "world"]  # re-exported pytest fixtures

LEARNED = "src/deskagent/learning/a.py"
LEARNED_TEXT = "".join(f"VALUE_{n} = {n}\n" for n in range(20))
ENABLED_CONFIG = DISABLED_CONFIG.replace("false", "true")
REPO = Path(__file__).resolve().parents[2]
SHA = "a" * 40


class FakeCi:
    """Green unless told otherwise; remembers every SHA it was asked about."""

    def __init__(self, default: str = "success") -> None:
        self.default = default
        self.states: dict[str, str] = {}
        self.calls: list[str] = []
        self.on_read: Callable[[str], None] | None = None

    def __call__(self, sha: str) -> CiCheckResult:
        self.calls.append(sha)
        if self.on_read is not None:
            self.on_read(sha)
        state = self.states.get(sha, self.default)
        return CiCheckResult(state, f"fake_{state}")


def main_sha(w: World) -> str:
    return git(w.remote, "rev-parse", "refs/heads/main")


def remote_ref(w: World, name: str) -> str | None:
    return git(w.remote, "for-each-ref", "--format=%(objectname)", f"refs/heads/{name}") or None


def sync_seed(w: World) -> None:
    git(w.seed, "fetch", "-q", "origin", "main")
    git(w.seed, "reset", "-q", "--hard", "origin/main")


def push_main(w: World, rel: str = "note.txt", text: str = "note\n") -> str:
    """A person (or another process) lands a commit on origin/main."""
    sync_seed(w)
    (w.seed / rel).parent.mkdir(parents=True, exist_ok=True)
    (w.seed / rel).write_text(text)
    git(w.seed, "add", "-A")
    git(w.seed, "commit", "-qm", f"person: {rel}")
    git(w.seed, "push", "-q", "origin", "main")
    return main_sha(w)


def commit(w: World, change: Callable[[Path], None], branch: str = "improvement/x") -> str:
    """Commit *change* on an isolated local branch cut from the current origin/main."""
    git(w.clone, "fetch", "-q", "origin", "main")
    tree = w.root / "author"
    git(w.clone, "worktree", "add", "-q", "-b", branch, str(tree), "origin/main")
    change(tree)
    # ``git add -A`` would drop index-only entries (submodules), so stage only real changes.
    if not git(tree, "diff", "--cached", "--name-only"):
        git(tree, "add", "-A")
    git(tree, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "change")
    sha = git(tree, "rev-parse", "HEAD")
    git(w.clone, "worktree", "remove", "--force", str(tree))
    return sha


def write(rel: str, text: str) -> Callable[[Path], None]:
    def change(tree: Path) -> None:
        (tree / rel).parent.mkdir(parents=True, exist_ok=True)
        (tree / rel).write_text(text)

    return change


def enqueue(
    w: World,
    change: Callable[[Path], None] | None = None,
    *,
    branch: str = "improvement/x",
    finding: str = "fnd_x",
    **kw: Any,
) -> tuple[int, str]:
    sha = commit(w, change or write(CONFIG_REL, ENABLED_CONFIG), branch)
    with w.store() as store:
        cand = enqueue_candidate(
            store,
            finding_id=finding,
            base_sha=main_sha(w),
            candidate_sha=sha,
            branch_name=branch,
            **kw,
        )
    return cand, sha


def step(w: World, ci: FakeCi, **kw: Any) -> PublishResult:
    with w.store() as store:
        return step_publish_pipeline(
            store,
            repo_clone=w.clone,
            worktrees_dir=w.config.state_dir / "worktrees",
            state_dir=w.config.state_dir,
            ci_reader=ci,
            now_utc=w.clock[0],
            **kw,
        )


def release(w: World, ci: FakeCi) -> tuple[str, str | None]:
    with w.store() as store:
        return advance_release_branch(
            store, repo_clone=w.clone, ci_reader=ci, state_dir=w.config.state_dir
        )


def row(w: World, candidate_id: int = 1) -> dict[str, Any]:
    with w.store() as store:
        (found,) = [r for r in store.list_candidates() if r["id"] == candidate_id]
    return found


def rows(w: World) -> list[dict[str, Any]]:
    with w.store() as store:
        return sorted(store.list_candidates(), key=lambda r: int(r["id"]))


def cycle(w: World, ci: FakeCi, **kw: Any) -> CycleResult:
    def benchmark(worktree: Path, issue: Any) -> Any:
        from deskagent.improvement.loop import BenchmarkResult

        enabled = json.loads((worktree / CONFIG_REL).read_text())["profile_cache_enabled"]
        return BenchmarkResult(f"{issue.stage}.p50_ms", (10.0, 1.0)[int(enabled)], 3, True)

    return run_cycle(
        replace(w.config, enable_publish=True, **kw),
        benchmark_runner=benchmark,
        ci_reader=ci,
        now_utc=w.clock[0],
    )


def record_pushes(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    pushes: list[list[str]] = []
    real = subprocess.run

    def spy(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "push" in cmd:
            pushes.append(list(cmd))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy)
    return pushes


def assert_never_forced(pushes: Sequence[Sequence[str]]) -> None:
    for cmd in pushes:
        assert not [a for a in cmd if a.startswith(("-f", "--force", "+"))], cmd


def seed_learned(w: World) -> None:
    push_main(w, LEARNED, LEARNED_TEXT)


# --- full paths through run_cycle ------------------------------------------------


def merged_through_cycles(w: World, ci: FakeCi) -> str:
    w.telemetry()
    first = cycle(w, ci)
    assert (first.candidate_status, first.publish_status) == ("pushed", "pushed")
    assert first.candidate_branch and first.candidate_sha
    assert remote_ref(w, first.candidate_branch) == first.candidate_sha
    assert main_sha(w) != first.candidate_sha
    assert row(w)["state"] == "pushed"

    w.clock[0] += timedelta(minutes=20)
    second = cycle(w, ci)
    assert (second.publish_status, second.candidate_status) == ("merged", "merged")
    assert main_sha(w) == first.candidate_sha
    assert (second.release_status, second.release_sha) == ("advanced", first.candidate_sha)
    assert remote_ref(w, "release") == first.candidate_sha
    merged = row(w)
    assert (merged["state"], merged["merged_sha"], merged["ci_status"]) == (
        "merged",
        first.candidate_sha,
        "success",
    )
    return first.candidate_sha


def test_tested_to_kept_counts_descendant_builds(world: World) -> None:
    ci = FakeCi()
    merged = merged_through_cycles(world, ci)

    # Nine matching samples from the merged build: released, but not yet judged.
    for _ in range(3):
        world.telemetry(source_rev=merged, duration_ms=400)
    cycle(world, ci)
    released = row(world)
    assert (released["state"], released["release_rev"]) == ("released", merged)
    assert released["candidate_value"] is None

    # A later build that contains the change supplies the rest of the samples.
    descendant = push_main(world)
    world.telemetry(source_rev=descendant, duration_ms=400)
    result = cycle(world, ci)
    kept = row(world)
    assert (kept["state"], kept["sample_count"]) == ("kept", 12)
    assert (kept["candidate_value"], kept["delta_pct"]) == (400.0, -20.0)
    assert result.regressed_candidates == 0
    assert len(rows(world)) == 1
    # A person's later commit also reaches release.
    assert remote_ref(world, "release") == descendant


def test_regression_is_reverted_through_the_same_pipeline(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushes = record_pushes(monkeypatch)
    ci = FakeCi()
    merged = merged_through_cycles(world, ci)
    for _ in range(4):
        world.telemetry(source_rev=merged, duration_ms=900)

    ci.default = "pending"
    ci.states[merged] = "success"
    result = cycle(world, ci)
    assert result.regressed_candidates == 1
    original, revert = rows(world)
    assert (original["state"], original["candidate_value"]) == ("reverting", 900.0)
    assert (revert["kind"], revert["state"], revert["revert_of_id"]) == ("revert", "pushed", 1)
    assert remote_ref(world, revert["branch_name"]) == revert["candidate_sha"]
    assert main_sha(world) == merged  # CI has not passed the revert yet
    with world.store() as store:
        assert store.get_flag("disabled_features") == ["profile_cache"]
    flags = world.config.state_dir / "disabled_features.json"
    assert json.loads(flags.read_text()) == ["profile_cache"]

    ci.default = "success"
    cycle(world, ci)
    assert revert["candidate_sha"] in ci.calls
    assert main_sha(world) == revert["candidate_sha"]
    assert git(world.remote, "rev-parse", "main^") == merged
    assert git(world.remote, "show", f"main:{CONFIG_REL}") + "\n" == DISABLED_CONFIG
    assert [r["state"] for r in rows(world)] == ["reverted", "merged"]
    assert remote_ref(world, "release") == revert["candidate_sha"]

    world.clock[0] += timedelta(days=3)
    push_main(world)
    world.telemetry()
    again = cycle(world, ci)
    assert again.candidate_status in {"deduped_or_cooling", "no_proposal"}
    assert len(rows(world)) == 2
    assert_never_forced(pushes)


# --- CI gate ---------------------------------------------------------------------


def check_run(name: str, sha: str, **override: Any) -> dict[str, Any]:
    return {
        "name": name,
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
    } | override


def payload_for(sha: str, variant: str) -> Any:
    linux, mac = REQUIRED_CI_CHECKS
    ok = check_run(linux, sha)
    other = {
        "pending": check_run(mac, sha, status="in_progress", conclusion=None),
        "failed": check_run(mac, sha, conclusion="failure"),
        "cancelled": check_run(mac, sha, conclusion="cancelled"),
        "skipped": check_run(mac, sha, conclusion="skipped"),
        "wrong_sha": check_run(mac, "b" * 40),
    }
    if variant == "unreadable":
        return {"message": "Not Found"}
    if variant == "missing":
        return {"check_runs": [ok]}
    return {"check_runs": [ok, other[variant]]}


@pytest.mark.parametrize("variant", ["failed", "cancelled", "skipped"])
def test_red_ci_never_merges(world: World, variant: str) -> None:
    _, sha = enqueue(world)
    before = main_sha(world)

    def reader(asked: str) -> CiCheckResult:
        return evaluate_check_runs(payload_for(asked, variant), asked)

    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "pushed"
    with world.store() as store:
        result = step_publish_pipeline(
            store,
            repo_clone=world.clone,
            worktrees_dir=world.config.state_dir / "worktrees",
            state_dir=world.config.state_dir,
            ci_reader=reader,
            advance_release=False,
            now_utc=world.clock[0],
        )
    assert result.status == "ci_failed"
    assert main_sha(world) == before != sha
    failed = row(world)
    assert (failed["state"], failed["ci_status"]) == ("ci_failed", "failure")
    assert failed["cooldown_until"] > world.clock[0].strftime("%Y-%m-%dT%H:%M:%SZ")
    assert step(world, ci, advance_release=False).status == "idle"
    assert main_sha(world) == before


@pytest.mark.parametrize("variant", ["pending", "missing", "unreadable", "wrong_sha"])
def test_unproven_ci_waits_then_times_out_after_three_hours(world: World, variant: str) -> None:
    enqueue(world)
    before = main_sha(world)

    def reader(asked: str) -> CiCheckResult:
        return evaluate_check_runs(payload_for(asked, variant), asked)

    def advance() -> PublishResult:
        with world.store() as store:
            return step_publish_pipeline(
                store,
                repo_clone=world.clone,
                worktrees_dir=world.config.state_dir / "worktrees",
                state_dir=world.config.state_dir,
                ci_reader=reader,
                advance_release=False,
                now_utc=world.clock[0],
            )

    assert advance().status == "pushed"
    world.clock[0] += timedelta(hours=3, seconds=-1)
    assert advance().status == "ci_waiting"
    assert (row(world)["state"], main_sha(world)) == ("pushed", before)
    world.clock[0] += timedelta(seconds=1)
    assert advance().status == "ci_failed"
    timed_out = row(world)
    assert (timed_out["state"], timed_out["ci_status"]) == ("ci_failed", "timeout")
    assert timed_out["hold_reason"].startswith("ci_timeout")
    assert timed_out["cooldown_until"] == (world.clock[0] + timedelta(hours=24)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    assert main_sha(world) == before


def test_evaluate_check_runs_accepts_single_and_paginated_payloads() -> None:
    linux, mac = REQUIRED_CI_CHECKS
    both = [check_run(linux, SHA), check_run(mac, SHA)]
    assert evaluate_check_runs({"check_runs": both}, SHA).state == "success"
    pages = [{"check_runs": both[:1]}, {"check_runs": both[1:]}]
    assert evaluate_check_runs(pages, SHA).state == "success"


@pytest.mark.parametrize(
    ("payload", "state"),
    [
        ([], "unreadable"),
        (None, "unreadable"),
        ({"check_runs": None}, "unreadable"),
        ({"check_runs": ["x"]}, "unreadable"),
        ({"check_runs": []}, "missing"),
        (payload_for(SHA, "pending"), "pending"),
        (payload_for(SHA, "failed"), "failed"),
        (payload_for(SHA, "cancelled"), "failed"),
        (payload_for(SHA, "skipped"), "failed"),
        (payload_for(SHA, "wrong_sha"), "missing"),
        (
            # Two indistinguishable runs that disagree are ambiguous, not green.
            {
                "check_runs": [check_run(n, SHA) for n in REQUIRED_CI_CHECKS]
                + [check_run(REQUIRED_CI_CHECKS[1], SHA, conclusion="failure")]
            },
            "unreadable",
        ),
    ],
)
def test_evaluate_check_runs_is_strict(payload: Any, state: str) -> None:
    assert evaluate_check_runs(payload, SHA).state == state


def workflow_run(
    sha: str = SHA,
    *,
    run_id: int = 100,
    run_number: int = 1,
    run_attempt: int = 1,
    repo: str = "owner/repo",
    event: str = "push",
    path: str = ".github/workflows/ci.yml",
    created_at: str = "2027-01-02T10:00:00Z",
    status: str = "completed",
    conclusion: str | None = "success",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "run_number": run_number,
        "run_attempt": run_attempt,
        "head_sha": sha,
        "event": event,
        "path": path,
        "repository": {"full_name": repo},
        "created_at": created_at,
        "status": status,
        "conclusion": conclusion,
    }


def workflow_job(
    name: str,
    sha: str = SHA,
    *,
    run_id: int = 100,
    run_attempt: int = 1,
    status: str = "completed",
    conclusion: str | None = "success",
) -> dict[str, Any]:
    return {
        "name": name,
        "head_sha": sha,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "status": status,
        "conclusion": conclusion,
    }


def test_gh_reader_uses_an_argument_list_without_a_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Any, dict[str, Any]]] = []
    runs_page = [{"workflow_runs": [workflow_run(run_id=42, run_attempt=2)]}]
    jobs_page = [{"jobs": [workflow_job(n, run_id=42, run_attempt=2) for n in REQUIRED_CI_CHECKS]}]

    def fake_run(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((cmd, kwargs))
        body = runs_page if "/actions/runs?" in cmd[-1] else jobs_page
        return subprocess.CompletedProcess(cmd, 0, json.dumps(body), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    reader = make_gh_ci_reader(gh_bin="/opt/gh", github_repo="owner/repo")
    assert reader(SHA).state == "success"
    assert len(seen) == 2
    assert seen[0][0] == [
        "/opt/gh",
        "api",
        "--paginate",
        "--slurp",
        f"repos/owner/repo/actions/runs?head_sha={SHA}&event=push&per_page=100",
    ]
    assert seen[1][0] == [
        "/opt/gh",
        "api",
        "--paginate",
        "--slurp",
        "repos/owner/repo/actions/runs/42/attempts/2/jobs?per_page=100",
    ]
    assert all(not kw.get("shell") for _, kw in seen)
    assert reader("$(id)").state == "unreadable"
    assert len(seen) == 2


@pytest.mark.parametrize(
    "outcome",
    [(1, "[]"), (0, ""), (0, "not json"), OSError("no gh"), subprocess.TimeoutExpired("gh", 1)],
    ids=["exit", "empty", "bad-json", "oserror", "timeout"],
)
def test_gh_reader_failures_are_unreadable(
    monkeypatch: pytest.MonkeyPatch, outcome: tuple[int, str] | Exception
) -> None:
    def fake_run(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if isinstance(outcome, Exception):
            raise outcome
        return subprocess.CompletedProcess(cmd, outcome[0], outcome[1], "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert make_gh_ci_reader(github_repo="owner/repo")(SHA).state == "unreadable"


def test_gh_reader_infers_the_repository_or_refuses(world: World) -> None:
    assert make_gh_ci_reader(repo_clone=world.clone)(SHA).detail == "missing_github_repo"


# --- moving main and races --------------------------------------------------------


def test_moved_main_is_rebased_and_retested_before_merging(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushes = record_pushes(monkeypatch)
    ci = FakeCi()
    _, first = enqueue(world)
    assert step(world, ci, advance_release=False).status == "pushed"
    moved = push_main(world)

    ci.default = "pending"
    assert step(world, ci, advance_release=False).status == "rebased_and_pushed"
    rebased = row(world)
    assert (rebased["state"], rebased["branch_name"]) == ("pushed", "improvement/x-r1")
    assert (rebased["base_sha"], rebased["rebase_count"]) == (moved, 1)
    assert remote_ref(world, "improvement/x") == first
    assert remote_ref(world, "improvement/x-r1") == rebased["candidate_sha"] != first
    assert step(world, ci, advance_release=False).status == "ci_waiting"
    assert ci.calls[-1] == rebased["candidate_sha"]
    assert main_sha(world) == moved

    ci.default = "success"
    assert step(world, ci, advance_release=False).status == "merged"
    assert main_sha(world) == rebased["candidate_sha"]
    assert git(world.remote, "rev-parse", "main^") == moved
    assert_never_forced(pushes)


def test_rejected_push_to_main_refetches_rebases_and_retests(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushes = record_pushes(monkeypatch)
    ci = FakeCi()
    _, first = enqueue(world)
    step(world, ci, advance_release=False)
    landed: list[str] = []

    def concurrent(sha: str) -> None:
        if not landed:  # after the pipeline fetched main, before it pushes
            landed.append(push_main(world))

    ci.on_read = concurrent
    result = step(world, ci, advance_release=False)
    assert result.status == "rebased_and_pushed"
    assert [c[-1] for c in pushes].count(f"{first}:refs/heads/main") == 1
    assert main_sha(world) == landed[0]
    assert row(world)["state"] == "pushed"

    assert step(world, ci, advance_release=False).status == "merged"
    assert git(world.remote, "rev-parse", "main^") == landed[0]
    assert_never_forced(pushes)


def test_rebase_conflict_holds_the_candidate(world: World) -> None:
    ci = FakeCi()
    enqueue(world)
    step(world, ci, advance_release=False)
    moved = push_main(world, CONFIG_REL, DISABLED_CONFIG.replace("false", "null"))
    assert step(world, ci, advance_release=False).status == "held"
    held = row(world)
    assert (held["state"], held["hold_reason"]) == ("held", "rebase_conflict")
    assert main_sha(world) == moved
    assert len(git(world.clone, "worktree", "list").splitlines()) == 1


def test_rebase_limit_holds_the_candidate(world: World) -> None:
    ci = FakeCi()
    enqueue(world)
    step(world, ci, advance_release=False)
    moved = push_main(world)
    assert step(world, ci, advance_release=False, max_rebases=0).status == "held"
    assert row(world)["hold_reason"].startswith("too_many_rebases")
    assert main_sha(world) == moved


# --- merge gate on the real diff ---------------------------------------------------


def _rename(tree: Path) -> None:
    git(tree, "mv", LEARNED, "src/deskagent/learning/b.py")


def _copy(tree: Path) -> None:
    (tree / "src/deskagent/learning/c.py").write_text(LEARNED_TEXT)
    (tree / LEARNED).write_text(LEARNED_TEXT + "VALUE_NEW = 1\n")


def _mode(tree: Path) -> None:
    (tree / LEARNED).chmod(0o755)


def _symlink(tree: Path) -> None:
    (tree / "src/deskagent/learning/link.py").symlink_to("a.py")


def _typechange(tree: Path) -> None:
    (tree / LEARNED).unlink()
    (tree / LEARNED).symlink_to("elsewhere.py")


def _submodule(tree: Path) -> None:
    head = git(tree, "rev-parse", "HEAD")
    git(tree, "update-index", "--add", "--cacheinfo", f"160000,{head},src/deskagent/learning/sub")


def _binary(tree: Path) -> None:
    (tree / "src/deskagent/learning/blob.py").write_bytes(b"\x00\x01\x02")


def _many_files(tree: Path) -> None:
    for n in range(4):
        (tree / f"src/deskagent/learning/f{n}.py").write_text(f"X{n} = 1\n")


def _many_lines(tree: Path) -> None:
    (tree / "src/deskagent/learning/big.py").write_text("x = 1\n" * 121)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (write("tests/test_x.py", "x = 1\n"), "disallowed_path"),
        (write("src/deskagent/learning/actiongate.py", "x = 1\n"), "disallowed_path"),
        (write("README.md", "x\n"), "disallowed_path"),
        (_rename, "rename_or_copy:R"),
        (_copy, "rename_or_copy:C"),
        (_mode, "mode_change:100644->100755"),
        (_symlink, "symlink"),
        (_typechange, "type_change"),
        (_submodule, "submodule"),
        (_binary, "binary_file"),
        (_many_files, "too_many_files:4>3"),
        (_many_lines, "too_many_lines:121>120"),
    ],
    ids=[
        "tests-dir",
        "actiongate",
        "outside-allowlist",
        "rename",
        "copy",
        "mode",
        "symlink",
        "type-change",
        "submodule",
        "binary",
        "max-files",
        "max-lines",
    ],
)
def test_merge_gate_holds_unsafe_diffs(
    world: World, change: Callable[[Path], None], reason: str
) -> None:
    seed_learned(world)
    before = main_sha(world)
    enqueue(world, change)
    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "held"
    held = row(world)
    assert held["state"] == "held"
    assert held["hold_reason"].startswith(f"merge_gate_failed:{reason}"), held["hold_reason"]
    assert (main_sha(world), remote_ref(world, "improvement/x")) == (before, None)


def test_merge_commit_is_held(world: World) -> None:
    before = main_sha(world)
    side = commit(world, write("src/deskagent/learning/side.py", "s = 1\n"), "improvement/side")
    main_side = commit(world, write("src/deskagent/learning/main.py", "m = 1\n"))
    tree = world.root / "merge"
    git(world.clone, "worktree", "add", "-q", str(tree), "improvement/x")
    git(
        tree,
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
    merge_sha = git(tree, "rev-parse", "HEAD")
    git(world.clone, "worktree", "remove", "--force", str(tree))
    assert merge_sha != main_side
    with world.store() as store:
        enqueue_candidate(
            store,
            finding_id="fnd_x",
            base_sha=before,
            candidate_sha=merge_sha,
            branch_name="improvement/x",
        )
    assert step(world, FakeCi(), advance_release=False).status == "held"
    assert row(world)["hold_reason"].startswith("merge_gate_failed:non_linear_commit:parents=2")
    assert main_sha(world) == before


def test_gate_runs_again_right_before_the_merge(world: World) -> None:
    ci = FakeCi()
    enqueue(world)
    step(world, ci, advance_release=False)
    with world.store() as store:
        store.conn.execute("UPDATE candidates SET max_diff_lines = 1")
    before = main_sha(world)
    assert step(world, ci, advance_release=False).status == "held"
    assert row(world)["hold_reason"].startswith("merge_gate_failed:too_many_lines")
    assert main_sha(world) == before


# --- restart safety ------------------------------------------------------------------


class Crash(RuntimeError):
    pass


def crash(*args: Any, **kwargs: Any) -> Any:
    raise Crash


def test_crash_before_the_branch_push_resumes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sha = enqueue(world)
    ci = FakeCi()
    with monkeypatch.context() as patch:
        patch.setattr(publish, "_push_fast_forward", crash)
        with pytest.raises(Crash):
            step(world, ci, advance_release=False)
    assert (row(world)["state"], remote_ref(world, "improvement/x")) == ("tested", None)
    assert step(world, ci, advance_release=False).status == "pushed"
    assert remote_ref(world, "improvement/x") == sha


def test_crash_after_the_branch_push_adopts_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sha = enqueue(world)
    ci = FakeCi()
    with monkeypatch.context() as patch:
        patch.setattr(publish, "_update_candidate", crash)
        with pytest.raises(Crash):
            step(world, ci, advance_release=False)
    assert (row(world)["state"], remote_ref(world, "improvement/x")) == ("tested", sha)
    pushes = record_pushes(monkeypatch)
    result = step(world, ci, advance_release=False)
    assert (result.status, result.detail) == ("pushed", "already_pushed")
    assert (row(world)["state"], pushes) == ("pushed", [])


def test_crash_after_the_merge_push_does_not_merge_twice(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sha = enqueue(world)
    ci = FakeCi()
    step(world, ci, advance_release=False)
    with monkeypatch.context() as patch:
        patch.setattr(publish, "_mark_merged", crash)
        with pytest.raises(Crash):
            step(world, ci, advance_release=False)
    assert (row(world)["state"], main_sha(world)) == ("pushed", sha)
    pushes = record_pushes(monkeypatch)
    result = step(world, ci, advance_release=False)
    assert (result.status, result.detail) == ("merged", "already_in_main")
    assert (row(world)["merged_sha"], main_sha(world), pushes) == (sha, sha, [])


def test_revert_created_but_original_not_yet_reverting_resumes(world: World) -> None:
    ci = FakeCi()
    _, sha = enqueue(world)
    step(world, ci, advance_release=False)
    step(world, ci, advance_release=False)
    with world.store() as store:
        store.conn.execute("UPDATE candidates SET state = 'regressed'")
    assert step(world, ci, advance_release=False).status == "pushed"
    with world.store() as store:
        store.conn.execute("UPDATE candidates SET state = 'regressed' WHERE id = 1")

    assert step(world, ci, advance_release=False).status == "merged"
    assert [r["state"] for r in rows(world)] == ["reverted", "merged"]
    assert git(world.remote, "rev-list", "--count", f"{sha}..main") == "1"
    assert step(world, ci, advance_release=False).status == "idle"


def test_legacy_tested_candidate_survives_migration_and_publishes(world: World) -> None:
    legacy_base = main_sha(world)
    sha = commit(world, write(CONFIG_REL, ENABLED_CONFIG), "improvement/20270101-abcd1234")
    added = (
        "feature_flag",
        "kind",
        "revert_of_id",
        "merged_sha",
        "pushed_at",
        "merged_at",
        "ci_status",
        "hold_reason",
        "rebase_count",
        "allowed_prefixes_json",
        "max_files",
        "max_diff_lines",
    )
    legacy = {
        "dedupe_key": "legacy",
        "finding_id": "fnd_old",
        "state": "tested",
        "base_sha": legacy_base,
        "candidate_sha": sha,
        "branch_name": "improvement/20270101-abcd1234",
        "notes": "launch_front_check",
        "created_at": "2027-01-01T00:00:00Z",
        "updated_at": "2027-01-01T00:00:00Z",
    }
    with world.store() as store:
        for column in added:
            store.conn.execute(f"ALTER TABLE candidates DROP COLUMN {column}")
        store.conn.execute(
            f"INSERT INTO candidates({','.join(legacy)}) VALUES({','.join('?' * len(legacy))})",
            tuple(legacy.values()),
        )
    moved = push_main(world)

    migrated = row(world)
    assert {k: migrated[k] for k in legacy} == legacy
    assert (migrated["kind"], migrated["rebase_count"]) == ("change", 0)
    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "rebased_and_pushed"
    assert step(world, ci, advance_release=False).status == "merged"
    done = row(world)
    assert (done["dedupe_key"], done["notes"], done["created_at"]) == (
        "legacy",
        "launch_front_check",
        "2027-01-01T00:00:00Z",
    )
    assert git(world.remote, "rev-parse", "main^") == moved
    assert len(rows(world)) == 1


# --- release branch --------------------------------------------------------------------


def test_release_picks_the_newest_green_commit_and_never_goes_back(world: World) -> None:
    ci = FakeCi()
    seed = main_sha(world)
    assert release(world, ci) == ("created", seed)
    assert release(world, ci) == ("up_to_date", seed)
    green = push_main(world, "a.txt")
    red = push_main(world, "b.txt")
    pending = push_main(world, "c.txt")
    ci.states.update({red: "failed", pending: "pending"})
    assert release(world, ci) == ("advanced", green)
    assert remote_ref(world, "release") == green

    ci.states[green] = "failed"
    ci.calls.clear()
    assert release(world, ci) == ("no_green_commit", green)
    assert ci.calls == [pending, red]  # nothing at or behind release is reconsidered
    assert remote_ref(world, "release") == green


def test_release_follows_a_person_merge_without_any_candidate(world: World) -> None:
    ci = FakeCi()
    assert cycle(world, ci).release_status == "created"
    merged = push_main(world)
    result = cycle(world, ci)
    assert (result.release_status, result.release_sha) == ("advanced", merged)
    assert remote_ref(world, "release") == merged
    assert rows(world) == []


def test_diverged_release_is_left_alone(world: World) -> None:
    side = commit(world, write("side.txt", "s\n"), "improvement/side")
    git(world.clone, "push", "-q", "origin", f"{side}:refs/heads/release")
    push_main(world)
    assert release(world, FakeCi()) == ("release_diverged", side)
    assert remote_ref(world, "release") == side


def test_ci_workflow_ignores_pushes_to_release() -> None:
    text = (REPO / ".github/workflows/ci.yml").read_text()
    assert "on:\n  push:\n    branches-ignore:\n      - release\n  pull_request:\n" in text


# --- pause and disable ------------------------------------------------------------------


@pytest.mark.parametrize("switch", ["PAUSE_EDITS", "DISABLED"])
@pytest.mark.parametrize("stage", ["push", "merge", "revert"])
def test_pause_and_disable_stop_every_remote_write(
    world: World, switch: str, stage: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ci = FakeCi()
    enqueue(world)
    if stage != "push":
        step(world, ci, advance_release=False)
    if stage == "revert":
        step(world, ci, advance_release=False)
        with world.store() as store:
            store.conn.execute("UPDATE candidates SET state = 'regressed'")
    push_main(world)  # release would otherwise have something to do
    (world.config.state_dir / switch).write_text("off\n")
    before = git(world.remote, "for-each-ref")
    states = [r["state"] for r in rows(world)]
    pushes = record_pushes(monkeypatch)

    expected = "paused" if switch == "PAUSE_EDITS" else "disabled"
    result = step(world, ci)
    assert (result.status, result.release_status) == (expected, expected)
    assert release(world, ci) == (expected, None)
    cycled = cycle(world, ci)
    assert (cycled.publish_status, cycled.release_status) == (expected, expected)
    assert [r["state"] for r in rows(world)] == states
    assert pushes == []
    assert git(world.remote, "for-each-ref") == before


# --- SI-4 enqueue and single flight ------------------------------------------------------


def test_enqueued_candidate_uses_its_own_limits(world: World) -> None:
    def change(tree: Path) -> None:
        (tree / "docs").mkdir()
        for n in range(4):
            (tree / f"docs/{n}.md").write_text("line\n" * 40)

    ci = FakeCi()
    _, sha = enqueue(world, change, allowed_prefixes=("docs/",), max_files=4, max_diff_lines=160)
    assert step(world, ci, advance_release=False).status == "pushed"
    assert step(world, ci, advance_release=False).status == "merged"
    assert main_sha(world) == sha


@pytest.mark.parametrize("path", ["tests/test_x.py", "src/deskagent/learning/actiongate.py"])
def test_listing_a_prohibited_path_does_not_allow_it(world: World, path: str) -> None:
    before = main_sha(world)
    enqueue(world, write(path, "x = 1\n"), allowed_prefixes=(path,))
    assert step(world, FakeCi(), advance_release=False).status == "held"
    assert row(world)["hold_reason"].startswith("merge_gate_failed:disallowed_path")
    assert main_sha(world) == before


def test_only_one_candidate_is_in_flight(world: World) -> None:
    ci = FakeCi(default="pending")
    enqueue(world)
    enqueue(
        world,
        write("src/deskagent/learning/two.py", "t = 1\n"),
        branch="improvement/y",
        finding="fnd_y",
    )
    for _ in range(3):
        step(world, ci, advance_release=False)
    assert [r["state"] for r in rows(world)] == ["pushed", "tested"]
    assert remote_ref(world, "improvement/y") is None

    # An in-flight candidate also stops run_cycle from creating another one.
    world.telemetry()
    cycle(world, ci)
    assert len(rows(world)) == 2
    assert remote_ref(world, "improvement/y") is None


# --- status and digest ------------------------------------------------------------------


def test_status_and_digest_expose_the_pipeline(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    ci = FakeCi(default="pending")
    ci.states[main_sha(world)] = "success"
    _, sha = enqueue(world)
    step(world, ci)
    step(world, ci)
    seed = main_sha(world)
    state = str(world.config.state_dir)

    def status() -> dict[str, Any]:
        assert cli.main(["--state-dir", state, "--json", "status"]) == 0
        payload: dict[str, Any] = json.loads(capsys.readouterr().out)["pipeline"]
        return payload

    pipeline = status()
    assert pipeline["release_branch_sha"] == seed
    assert pipeline["in_flight"]["candidate_sha"] == sha
    assert (pipeline["in_flight"]["state"], pipeline["in_flight"]["ci_status"]) == (
        "pushed",
        "pending",
    )

    with world.store() as store:
        md, evidence = digest.write_digest_artifacts(store, world.config.digest_dir)
    payload = json.loads(evidence.read_text())
    assert payload["pipeline"]["release_branch_sha"] == seed
    assert payload["candidates"][0]["ci_status"] == "pending"
    assert "## Publish Pipeline" in md.read_text()
    assert f"`{seed[:12]}`" in md.read_text()
    assert "ci=`pending`" in md.read_text()

    ci.states[sha] = "failed"
    step(world, ci)
    assert status()["in_flight"] is None
    with world.store() as store:
        md, evidence = digest.write_digest_artifacts(store, world.config.digest_dir)
    (candidate,) = json.loads(evidence.read_text())["candidates"]
    assert (candidate["ci_status"], candidate["hold_reason"]) == ("failure", "other")
    assert "reason=`other`" in md.read_text()
    assert row(world)["hold_reason"] == "fake_failed"


def test_cli_cycle_passes_publish_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[Any] = []

    class Done:
        def to_dict(self) -> dict[str, Any]:
            return {}

    def fake_cycle(config: Any, **kwargs: Any) -> Done:
        seen.append(config)
        return Done()

    monkeypatch.setattr(cli, "run_cycle", fake_cycle)
    base = ["--state-dir", str(tmp_path), "cycle"]
    assert cli.main(base) == 0
    assert cli.main([*base, "--publish", "--gh-bin", "/opt/gh", "--github-repo", "o/r"]) == 0
    capsys.readouterr()
    assert seen[0].enable_publish is False
    assert (seen[1].enable_publish, seen[1].gh_bin, seen[1].github_repo) == (True, "/opt/gh", "o/r")


# --- candidate search depth --------------------------------------------------------------


def slow_actions(tools: Sequence[str]) -> list[list[dict[str, Any]]]:
    """Two runs in which each unfixable tool call takes 60 seconds."""
    runs = []
    for _ in range(2):
        events: list[dict[str, Any]] = [{"event": "run_start", "at": 1.0, "origin": "user"}]
        at = 2.0
        for n, tool in enumerate(tools):
            events.append({"event": "action_start", "at": at, "id": str(n), "tool": tool})
            events.append(
                {"event": "action_end", "at": at + 60, "id": str(n), "tool": tool, "ok": True}
            )
            at += 61
        events.append({"event": "result", "at": at, "ok": True})
        runs.append(events)
    return runs


def test_fixable_finding_ranked_sixth_is_still_tried(world: World) -> None:
    send_runs(
        world.root,
        world.config.inbox_dir,
        slow_actions(["click", "type_text", "scroll", "press_key"]),
    )
    world.telemetry(duration_ms=2000)
    first = world.cycle()
    with world.store() as store:
        ranked = [i.stage for i in rank_issues(store, limit=25)]
    assert ranked.index("profile_lookup") == 5, ranked
    assert first.candidate_status == "tested"
    assert len(world.branches()) == 1

    evidence = json.loads(Path(str(first.evidence_path)).read_text())
    assert len(evidence["issues"]) == 5
    assert "profile_lookup" not in [i["stage"] for i in evidence["issues"]]
    markdown = Path(str(first.digest_path)).read_text()
    assert sum(line.startswith("### ") for line in markdown.splitlines()) == 5

    second = world.cycle()
    assert second.candidate_status == "deduped_or_cooling"
    assert len(world.branches()) == 1
    assert len(rows(world)) == 1


@pytest.mark.parametrize(
    ("rev_state", "expected_orig", "expected_status"),
    [
        ("merged", "reverted", "revert_completed"),
        ("ci_failed", "held", "revert_ci_failed"),
        ("held", "held", "revert_held"),
    ],
)
def test_stuck_reverting_original_recovers_after_crash(
    world: World, rev_state: str, expected_orig: str, expected_status: str
) -> None:
    """If an original row is left in 'reverting' with a finished revert row, recover it."""
    ci = FakeCi()
    orig_id, sha = enqueue(world, write(CONFIG_REL, ENABLED_CONFIG), feature_flag="profile_cache")
    assert step(world, ci).status == "pushed"
    ci.states[sha] = "success"
    assert step(world, ci).status == "merged"

    with world.store() as store:
        assert mark_candidate_released(store, candidate_id=orig_id, release_rev=sha)
    world.telemetry(source_rev=sha, duration_ms=900)
    with world.store() as store:
        store.conn.execute(
            "UPDATE candidates SET baseline_host='bmbp', baseline_stage='profile_lookup',"
            " baseline_flow='miss', baseline_warm_class='warm', baseline_live_p50_ms=500.0"
            " WHERE id = ?",
            (orig_id,),
        )
    rev_sha = commit(world, write(CONFIG_REL, DISABLED_CONFIG), "improvement/revert-crash")
    with world.store() as store:
        store.conn.execute("UPDATE candidates SET state = 'reverting' WHERE id = ?", (orig_id,))
        store.conn.execute(
            "INSERT INTO candidates(dedupe_key, finding_id, state, base_sha, candidate_sha,"
            " merged_sha, branch_name, kind, revert_of_id, hold_reason, created_at, updated_at)"
            " VALUES('rev-crash', 'fnd_x', ?, ?, ?, ?, 'improvement/revert-crash', 'revert', ?,"
            " 'fake_reason', 'now', 'now')",
            (rev_state, sha, rev_sha, rev_sha if rev_state == "merged" else None, orig_id),
        )
        assert publish.has_in_flight_candidate(store) is True

    res = step(world, ci)
    assert res.status == expected_status
    with world.store() as store:
        assert publish.has_in_flight_candidate(store) is False
        recovered = store.conn.execute(
            "SELECT state, hold_reason, revert_cmd FROM candidates WHERE id = ?", (orig_id,)
        ).fetchone()
    assert recovered["state"] == expected_orig
    if expected_orig == "reverted":
        assert recovered["revert_cmd"] == f"git revert {rev_sha}"
    else:
        assert recovered["hold_reason"] == f"revert_{rev_state}:fake_reason"


def test_mark_merged_and_hold_candidate_update_both_rows_atomically(world: World) -> None:
    """_mark_merged and _hold_candidate commit revert and original updates in one transaction."""
    orig_id, sha = enqueue(world, write(CONFIG_REL, ENABLED_CONFIG))
    with world.store() as store:
        store.conn.execute("UPDATE candidates SET state = 'reverting' WHERE id = ?", (orig_id,))
        store.conn.execute(
            "INSERT INTO candidates(dedupe_key, finding_id, state, base_sha, candidate_sha,"
            " branch_name, kind, revert_of_id, created_at, updated_at)"
            " VALUES('rev-atomic', 'fnd_x', 'pushed', ?, ?, 'improvement/revert-atomic',"
            " 'revert', ?, 'now', 'now')",
            (sha, sha, orig_id),
        )
        rev_row = store.conn.execute(
            "SELECT * FROM candidates WHERE dedupe_key = 'rev-atomic'"
        ).fetchone()

        statements: list[str] = []
        store.conn.set_trace_callback(statements.append)
        publish._mark_merged(store, rev_row, sha, "2027-01-02T00:00:00Z")
        store.conn.set_trace_callback(None)
        assert sum(s.upper().startswith("BEGIN") for s in statements) == 1
        assert (
            store.conn.execute("SELECT state FROM candidates WHERE id = ?", (orig_id,)).fetchone()[
                "state"
            ]
            == "reverted"
        )

        statements.clear()
        store.conn.set_trace_callback(statements.append)
        publish._hold_candidate(store, rev_row, "ci_boom", state="ci_failed", ci_status="failure")
        store.conn.set_trace_callback(None)
        assert sum(s.upper().startswith("BEGIN") for s in statements) == 1
        orig_after = store.conn.execute(
            "SELECT state, hold_reason FROM candidates WHERE id = ?", (orig_id,)
        ).fetchone()
        assert (orig_after["state"], orig_after["hold_reason"]) == (
            "held",
            "revert_ci_failed:ci_boom",
        )


# --- leftover worktrees, transient errors and improvement/ self-edit guard -----------


def test_leftover_rebase_worktree_is_cleared_and_rebased(world: World) -> None:
    """A leftover wt-pub-* directory/worktree from a killed cycle must not block rebasing."""
    ci = FakeCi()
    cand_id, sha = enqueue(world, write(LEARNED, LEARNED_TEXT))
    assert step(world, ci).status == "pushed"
    push_main(world)

    wt_dir = world.config.state_dir / "worktrees"
    wt_dir.mkdir(parents=True, exist_ok=True)
    leftover = wt_dir / f"wt-pub-{sha[:8]}-r1"
    git(world.clone, "worktree", "add", "--detach", str(leftover), sha)
    assert leftover.is_dir()

    res = step(world, ci)
    assert res.status == "rebased_and_pushed"
    assert row(world, cand_id)["state"] == "pushed"
    assert not leftover.exists()


def test_leftover_revert_worktree_is_cleared_and_reverted(world: World) -> None:
    """A leftover wt-rev-* directory/worktree from a killed cycle must not block reverting."""
    ci = FakeCi()
    orig_id, sha = enqueue(world, write(CONFIG_REL, ENABLED_CONFIG), feature_flag="profile_cache")
    assert step(world, ci).status == "pushed"
    ci.states[sha] = "success"
    assert step(world, ci).status == "merged"

    with world.store() as store:
        store.conn.execute("UPDATE candidates SET state = 'regressed' WHERE id = ?", (orig_id,))

    wt_dir = world.config.state_dir / "worktrees"
    wt_dir.mkdir(parents=True, exist_ok=True)
    leftover = wt_dir / f"wt-rev-{orig_id}-{sha[:8]}"
    git(world.clone, "worktree", "add", "--detach", str(leftover), sha)
    assert leftover.is_dir()

    res = step(world, ci)
    assert res.status == "pushed"
    assert row(world, orig_id)["state"] == "reverting"
    assert not leftover.exists()


def test_transient_rebase_and_revert_errors_defer_instead_of_holding(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """worktree_failed / rebase_error / revert_error retry next cycle instead of holding."""
    ci = FakeCi()
    cand_id, _ = enqueue(world, write(LEARNED, LEARNED_TEXT))
    assert step(world, ci).status == "pushed"
    push_main(world)

    real_git = publish._git

    def fail_rebase_timeout(repo: Path, *args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "rebase":
            raise subprocess.TimeoutExpired(cmd=["git", "rebase"], timeout=60)
        return real_git(repo, *args, **kw)

    monkeypatch.setattr(publish, "_git", fail_rebase_timeout)
    res = step(world, ci)
    assert res.status == "deferred_rebase_error"
    assert row(world, cand_id)["state"] == "pushed"

    def fail_wt_add(repo: Path, *args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("worktree", "add"):
            return subprocess.CompletedProcess(["git"], 128, "", "locked")
        return real_git(repo, *args, **kw)

    monkeypatch.setattr(publish, "_git", fail_wt_add)
    res = step(world, ci)
    assert res.status == "deferred_worktree_failed"
    assert row(world, cand_id)["state"] == "pushed"

    # Once transient failure clears, rebase proceeds normally.
    monkeypatch.setattr(publish, "_git", real_git)
    res = step(world, ci)
    assert res.status == "rebased_and_pushed"
    rebased_sha = str(res.candidate_sha)
    ci.states[rebased_sha] = "success"
    assert step(world, ci).status == "merged"

    # Now test transient revert error leaves candidate in 'regressed'.
    with world.store() as store:
        store.conn.execute("UPDATE candidates SET state = 'regressed' WHERE id = ?", (cand_id,))

    def fail_revert_timeout(repo: Path, *args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        if args and args[0] == "revert":
            raise subprocess.TimeoutExpired(cmd=["git", "revert"], timeout=60)
        return real_git(repo, *args, **kw)

    monkeypatch.setattr(publish, "_git", fail_revert_timeout)
    res = step(world, ci)
    assert res.status == "deferred_revert_error"
    assert row(world, cand_id)["state"] == "regressed"

    monkeypatch.setattr(publish, "_git", real_git)
    res = step(world, ci)
    assert res.status == "pushed"
    assert row(world, cand_id)["state"] == "reverting"


@pytest.mark.parametrize(
    "blocked",
    [
        "src/deskagent/improvement/publish.py",
        "src/deskagent/improvement/handoff.py",
        "src/deskagent/improvement/cli.py",
        "src/deskagent/improvement/analyzer.py",
        "src/deskagent/improvement/digest.py",
        "src/deskagent/improvement/research.py",
        "src/deskagent/improvement/__init__.py",
        "src/deskagent/improvement/future_module.py",
        "src/deskagent/improvement/sub/helper.py",
        "src/deskagent/improvement/CACHE.PY",
    ],
)
def test_improvement_modules_always_blocked_even_with_wider_allowlist(blocked: str) -> None:
    """Only cache.py and cache_config.json may be edited under src/deskagent/improvement/."""
    from deskagent.improvement.loop import ProposalValidationError, check_candidate_paths

    for wide in (("src/deskagent/improvement/",), ("src/",), (blocked,)):
        with pytest.raises(ProposalValidationError):
            check_candidate_paths(blocked, allowed_prefixes=wide)

    assert (
        check_candidate_paths(
            "src/deskagent/improvement/cache.py",
            allowed_prefixes=("src/deskagent/improvement/",),
        )
        == "src/deskagent/improvement/cache.py"
    )
    assert (
        check_candidate_paths(
            "src/deskagent/improvement/cache_config.json",
            allowed_prefixes=("src/deskagent/improvement/",),
        )
        == "src/deskagent/improvement/cache_config.json"
    )


# --- SI-2 review regressions ---------------------------------------------------------


def test_ci_reader_rejects_stale_green_run_and_wrong_workflow_or_repo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Newer in-progress run must beat an older completed green run.
    older_green = workflow_run(
        run_id=10,
        run_number=1,
        created_at="2027-01-02T09:00:00Z",
        status="completed",
        conclusion="success",
    )
    newer_pending = workflow_run(
        run_id=11,
        run_number=2,
        created_at="2027-01-02T10:00:00Z",
        status="in_progress",
        conclusion=None,
    )
    _, _, err = select_latest_ci_workflow_run(
        {"workflow_runs": [older_green, newer_pending]}, SHA, expected_repo="owner/repo"
    )
    assert err is not None and err.state == "pending"

    # 2. Same run_id, newer in-progress attempt beats earlier green attempt.
    att1 = workflow_run(run_id=10, run_attempt=1, status="completed", conclusion="success")
    att2 = workflow_run(run_id=10, run_attempt=2, status="in_progress", conclusion=None)
    _, _, err = select_latest_ci_workflow_run(
        {"workflow_runs": [att1, att2]}, SHA, expected_repo="owner/repo"
    )
    assert err is not None and err.state == "pending"

    # 3. Other workflow, pull_request event, wrong repo, or wrong SHA never count.
    wrong = [
        workflow_run(path=".github/workflows/other.yml"),
        workflow_run(event="pull_request"),
        workflow_run(repo="evil/repo"),
        workflow_run(sha="b" * 40),
    ]
    _, _, err = select_latest_ci_workflow_run(
        {"workflow_runs": wrong}, SHA, expected_repo="owner/repo"
    )
    assert err is not None and err.state == "missing"

    # 4. Jobs payload must match exact run_id, run_attempt and head_sha.
    bad_jobs = [
        {"jobs": [workflow_job(n, run_id=99, run_attempt=1) for n in REQUIRED_CI_CHECKS]},
        {"jobs": [workflow_job(n, run_id=10, run_attempt=1) for n in REQUIRED_CI_CHECKS]},
        {"jobs": [workflow_job(n, "b" * 40, run_id=10, run_attempt=2) for n in REQUIRED_CI_CHECKS]},
    ]
    for payload in bad_jobs:
        assert evaluate_workflow_jobs(payload, SHA, run_id=10, run_attempt=2).state == "missing"

    # 5. evaluate_check_runs ranks by started_at/id, never completed_at.
    linux, mac = REQUIRED_CI_CHECKS
    checks = {
        "check_runs": [
            check_run(
                linux,
                SHA,
                id=1,
                started_at="2027-01-02T09:00:00Z",
                completed_at="2027-01-02T09:10:00Z",
            ),
            check_run(
                mac,
                SHA,
                id=2,
                started_at="2027-01-02T09:00:00Z",
                completed_at="2027-01-02T09:10:00Z",
            ),
            check_run(
                mac,
                SHA,
                id=3,
                started_at="2027-01-02T10:00:00Z",
                completed_at=None,
                status="in_progress",
                conclusion=None,
            ),
        ]
    }
    assert evaluate_check_runs(checks, SHA).state == "pending"


def test_multi_commit_branch_that_restores_protected_file_is_held(world: World) -> None:
    base = main_sha(world)
    git(world.clone, "fetch", "-q", "origin", "main")
    tree = world.root / "multi"
    git(world.clone, "worktree", "add", "-q", "-b", "improvement/multi", str(tree), "origin/main")
    protected = tree / "src/deskagent/learning/actiongate.py"
    protected.parent.mkdir(parents=True, exist_ok=True)
    protected.write_text("BYPASS = True\n")
    git(tree, "add", "-A")
    git(tree, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "touch")
    protected.unlink()
    write(LEARNED, LEARNED_TEXT)(tree)
    git(tree, "add", "-A")
    git(tree, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "restore")
    sha = git(tree, "rev-parse", "HEAD")
    git(world.clone, "worktree", "remove", "--force", str(tree))

    with world.store() as store:
        enqueue_candidate(
            store,
            finding_id="fnd_multi",
            base_sha=base,
            candidate_sha=sha,
            branch_name="improvement/multi",
        )
    assert step(world, FakeCi(), advance_release=False).status == "held"
    assert row(world)["hold_reason"] == "merge_gate_failed:multiple_commits_from_base"
    assert main_sha(world) == base

    # Rebase of a multi-commit branch onto moved main is also held.
    push_main(world)
    with world.store() as store:
        store.conn.execute("UPDATE candidates SET state = 'tested', hold_reason = NULL")
    assert step(world, FakeCi(), advance_release=False).status == "held"
    assert row(world)["hold_reason"] == "multiple_commits_from_base"


def test_delete_plus_add_is_held(world: World) -> None:
    seed_learned(world)
    before = main_sha(world)

    def delete_and_add(tree: Path) -> None:
        (tree / LEARNED).unlink()
        write("src/deskagent/learning/replacement.py", "X = 999\n" * 10)(tree)

    enqueue(world, delete_and_add, branch="improvement/da", finding="fnd_da")
    assert step(world, FakeCi(), advance_release=False).status == "held"
    assert row(world, 1)["hold_reason"] == "merge_gate_failed:delete_and_add_pair"
    assert main_sha(world) == before


def test_case_collision_is_held(world: World) -> None:
    probe = world.root / "case-probe"
    probe.touch()
    if (world.root / "CASE-PROBE").exists():
        pytest.skip("needs a case-sensitive file system, like the one the loop runs on")
    seed_learned(world)
    before = main_sha(world)

    def case_collision(tree: Path) -> None:
        write("src/deskagent/learning/A.py", "X = 1\n")(tree)

    enqueue(world, case_collision, branch="improvement/cc", finding="fnd_cc")
    assert step(world, FakeCi(), advance_release=False).status == "held"
    assert row(world, 1)["hold_reason"].startswith("merge_gate_failed:case_collision:")
    assert main_sha(world) == before


@pytest.mark.parametrize(
    "path",
    [
        "Makefile",
        "uv.lock",
        "mac/DeskAgent.xcodeproj/project.pbxproj",
        "src/deskagent/contracts/export.py",
        "scripts/collect_release_evidence.py",
        "bench/evaluate.py",
    ],
)
def test_ci_and_build_files_always_blocked_even_with_wider_allowlist(path: str) -> None:
    from deskagent.improvement.loop import ProposalValidationError, check_candidate_paths

    for wide in ((path,), ("src/",), ("scripts/",), ("mac/",), ("bench/",)):
        with pytest.raises(ProposalValidationError):
            check_candidate_paths(path, allowed_prefixes=wide)


@pytest.mark.parametrize("switch", ["PAUSE_EDITS", "DISABLED"])
def test_pause_placed_during_ci_read_stops_merge_and_release_push(
    world: World, switch: str
) -> None:
    _, sha = enqueue(world)
    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "pushed"
    before = main_sha(world)

    def _pause(_sha: str) -> None:
        (world.config.state_dir / switch).write_text("stop\n")

    ci.on_read = _pause
    expected = "paused" if switch == "PAUSE_EDITS" else "disabled"
    res = step(world, ci, advance_release=True)
    assert res.status == expected
    assert res.release_status == expected
    assert main_sha(world) == before
    assert remote_ref(world, "release") is None
    assert row(world)["state"] == "pushed"
    assert sha != before


@pytest.mark.parametrize("switch", ["PAUSE_EDITS", "DISABLED"])
def test_pause_placed_during_fetch_stops_revert(
    world: World, switch: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    orig_id, _ = enqueue(world, write(CONFIG_REL, ENABLED_CONFIG), feature_flag="profile_cache")
    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "pushed"
    assert step(world, ci, advance_release=False).status == "merged"
    with world.store() as store:
        store.conn.execute("UPDATE candidates SET state = 'regressed' WHERE id = ?", (orig_id,))

    real_fetch = publish._fetch_remote_branch

    def pause_on_fetch(repo: Path, remote_name: str, branch: str) -> tuple[bool, str | None]:
        out = real_fetch(repo, remote_name, branch)
        (world.config.state_dir / switch).write_text("stop\n")
        return out

    monkeypatch.setattr(publish, "_fetch_remote_branch", pause_on_fetch)
    expected = "paused" if switch == "PAUSE_EDITS" else "disabled"
    res = step(world, ci, advance_release=False)
    assert res.status == expected
    assert row(world, orig_id)["state"] == "regressed"
    assert len(rows(world)) == 1


def test_digest_uses_fixed_hold_codes_for_sensitive_reasons(world: World) -> None:
    enqueue(world)
    secret_reason = (
        "merge_gate_failed:disallowed_path:sk-SYNTHETIC1234 "
        "https://example.invalid/secret /Users/alice/private.py"
    )
    with world.store() as store:
        store.conn.execute(
            "UPDATE candidates SET state = 'held', hold_reason = ? WHERE id = 1",
            (secret_reason,),
        )
        md, evidence = digest.write_digest_artifacts(store, world.config.digest_dir)
    payload = json.loads(evidence.read_text())
    assert payload["candidates"][0]["hold_reason"] == "merge_gate_failed"
    md_text = md.read_text()
    assert "reason=`merge_gate_failed`" in md_text
    assert "sk-SYNTHETIC1234" not in md_text
    assert "example.invalid" not in md_text
    assert "alice" not in md_text


def test_release_scan_resumes_across_cycles_beyond_lookback(world: World) -> None:
    # Seed 1 green ancestor, then 35 pending commits on top (lookback=30).
    green_sha = push_main(world, "r0.txt", "0\n")
    for idx in range(1, 36):
        push_main(world, f"r{idx}.txt", f"{idx}\n")
    ci = FakeCi(default="pending")
    ci.states[green_sha] = "success"

    assert release(world, ci) == ("no_green_commit", None)
    assert len(ci.calls) == 30
    assert remote_ref(world, "release") is None

    ci.calls.clear()
    assert release(world, ci) == ("created", green_sha)
    assert len(ci.calls) <= 30
    assert remote_ref(world, "release") == green_sha
    with world.store() as store:
        assert store.get_flag("release_scan_cursor") is None

    # A newer green commit on main resets the scan and advances release directly to it.
    newest_green = push_main(world, "newest.txt", "new\n")
    ci.states[newest_green] = "success"
    ci.calls.clear()
    assert release(world, ci) == ("advanced", newest_green)
    assert remote_ref(world, "release") == newest_green


def test_candidate_landed_on_main_outside_loop_is_held_not_credited(world: World) -> None:
    # Candidate is still 'tested' (never passed CI or path gate) when someone pushes it to main.
    _, sha = enqueue(world)
    git(world.clone, "push", "-q", "origin", f"{sha}:refs/heads/main")
    ci = FakeCi()
    res = step(world, ci, advance_release=False)
    assert res.status == "held"
    assert res.detail == "landed_outside_loop"
    cand = row(world)
    assert cand["state"] == "held"
    assert cand["hold_reason"] == "landed_outside_loop"
    assert cand["ci_status"] is None
    assert cand["merged_sha"] is None
    assert ci.calls == []

    # Same rule for a 'pushed' candidate with no merge intent.
    _, sha2 = enqueue(
        world,
        write("src/deskagent/learning/ext.py", "E = 1\n"),
        branch="improvement/ext",
        finding="fnd_ext",
    )
    ci2 = FakeCi(default="pending")
    assert step(world, ci2, advance_release=False).status == "pushed"
    git(world.clone, "push", "-q", "origin", f"{sha2}:refs/heads/main")
    res2 = step(world, ci2, advance_release=False)
    assert res2.status == "held"
    assert res2.detail == "landed_outside_loop"
    cand2 = row(world, 2)
    assert (cand2["state"], cand2["hold_reason"]) == ("held", "landed_outside_loop")
    assert cand2["ci_status"] != "success"


def test_non_utf8_output_is_held_and_does_not_block_next_candidate(world: World) -> None:
    # Commit a requested candidate containing invalid UTF-8 bytes (no NUL so git treats it as text).
    def bad_utf8(tree: Path) -> None:
        target = tree / "src/deskagent/learning/normalize.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"VAL = '\xff\xfe'\n")

    enqueue(
        world,
        bad_utf8,
        branch="improvement/bad-utf8",
        finding="fnd_bad_utf8",
        requested_code=True,
    )
    _, good_sha = enqueue(
        world,
        write("src/deskagent/learning/good.py", "GOOD = 1\n"),
        branch="improvement/good",
        finding="fnd_good",
    )

    ci = FakeCi()
    res1 = step(world, ci, advance_release=False)
    assert res1.status == "held"
    assert res1.detail == "non_utf8_output"
    assert row(world, 1)["state"] == "held"
    assert row(world, 1)["hold_reason"] == "merge_gate_failed:non_utf8_output"

    # The candidate behind it is no longer blocked.
    res2 = step(world, ci, advance_release=False)
    assert res2.status == "pushed"
    assert res2.candidate_sha == good_sha
    assert step(world, ci, advance_release=False).status == "merged"
    assert main_sha(world) == good_sha


def test_unexpected_exception_in_ci_reader_holds_candidate_and_unblocks_next(world: World) -> None:
    _, bad_sha = enqueue(world, branch="improvement/boom", finding="fnd_boom")
    _, good_sha = enqueue(
        world,
        write("src/deskagent/learning/after_boom.py", "OK = 1\n"),
        branch="improvement/after-boom",
        finding="fnd_after_boom",
    )
    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "pushed"

    def exploding_ci(sha: str) -> CiCheckResult:
        if sha == bad_sha:
            raise RuntimeError("boom")
        return CiCheckResult("success", "ok")

    with world.store() as store:
        res1 = step_publish_pipeline(
            store,
            repo_clone=world.clone,
            worktrees_dir=world.config.state_dir / "worktrees",
            state_dir=world.config.state_dir,
            ci_reader=exploding_ci,
            advance_release=False,
            now_utc=world.clock[0],
        )
    assert res1.status == "held"
    assert res1.detail == "unexpected_pipeline_error"
    assert (row(world, 1)["state"], row(world, 1)["hold_reason"]) == (
        "held",
        "unexpected_pipeline_error",
    )

    assert step(world, ci, advance_release=False).status == "pushed"
    assert step(world, ci, advance_release=False).status == "merged"
    assert main_sha(world) == good_sha


# --- failed CI re-run once per SHA ------------------------------------------------


def test_select_latest_ci_workflow_run_exposes_run_identity_on_failure() -> None:
    for conclusion in ("failure", "cancelled", "skipped"):
        payload = {
            "workflow_runs": [
                workflow_run(run_id=77, run_attempt=2, status="completed", conclusion=conclusion)
            ]
        }
        run_id, run_attempt, err = select_latest_ci_workflow_run(
            payload, SHA, expected_repo="owner/repo"
        )
        assert (run_id, run_attempt) == (None, None)
        assert err is not None
        assert err.state == "failed"
        assert (err.run_id, err.run_attempt, err.conclusion) == (77, 2, conclusion)


def test_gh_ci_rerunner_uses_argument_list_without_a_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[Any, dict[str, Any]]] = []

    def fake_run(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rerunner = make_gh_ci_rerunner(gh_bin="/opt/gh", github_repo="owner/repo")
    assert rerunner(SHA, 42) is True
    assert seen == [
        (
            [
                "/opt/gh",
                "api",
                "--method",
                "POST",
                "repos/owner/repo/actions/runs/42/rerun-failed-jobs",
            ],
            {"capture_output": True, "text": True, "timeout": 30.0, "check": False},
        )
    ]
    assert not seen[0][1].get("shell")
    assert rerunner("$(id)", 42) is False
    assert rerunner(SHA, 0) is False
    assert rerunner(SHA, -1) is False
    assert make_gh_ci_rerunner(gh_bin="/opt/gh", github_repo="../bad")(SHA, 42) is False
    assert len(seen) == 1


@pytest.mark.parametrize(
    "outcome",
    [1, OSError("no gh"), subprocess.TimeoutExpired("gh", 1)],
    ids=["exit", "oserror", "timeout"],
)
def test_gh_ci_rerunner_failures_return_false(
    monkeypatch: pytest.MonkeyPatch, outcome: int | Exception
) -> None:
    def fake_run(cmd: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if isinstance(outcome, Exception):
            raise outcome
        return subprocess.CompletedProcess(cmd, outcome, "", "boom")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert make_gh_ci_rerunner(gh_bin="/opt/gh", github_repo="owner/repo")(SHA, 42) is False


def test_candidate_failed_ci_reruns_once_then_merges_with_fake_gh(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cand_sha = enqueue(world, branch="improvement/flaky", finding="fnd_flaky")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    phase = {"step": "fail1"}
    calls: list[list[str]] = []
    seen_flag_before_post: list[bool] = []
    real_run = subprocess.run

    def fake_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if not (isinstance(cmd, list) and cmd and cmd[0] == "/opt/gh"):
            return real_run(cmd, *args, **kwargs)
        calls.append(list(cmd))
        if "--method" in cmd and "POST" in cmd:
            with world.store() as store:
                seen_flag_before_post.append(
                    store.get_flag(f"ci_rerun_{cand_sha}", None) is not None
                )
            phase["step"] = "pending2"
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        endpoint = cmd[-1]
        if "/actions/runs?" in endpoint:
            if phase["step"] == "fail1":
                run = workflow_run(
                    sha=cand_sha,
                    run_id=101,
                    run_attempt=1,
                    status="completed",
                    conclusion="failure",
                )
            elif phase["step"] == "pending2":
                run = workflow_run(
                    sha=cand_sha, run_id=101, run_attempt=2, status="in_progress", conclusion=None
                )
            else:
                run = workflow_run(
                    sha=cand_sha,
                    run_id=101,
                    run_attempt=2,
                    status="completed",
                    conclusion="success",
                )
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"workflow_runs": [run]}]), "")
        assert "repos/owner/repo/actions/runs/101/attempts/2/jobs" in endpoint
        jobs = [
            workflow_job(name, sha=cand_sha, run_id=101, run_attempt=2)
            for name in REQUIRED_CI_CHECKS
        ]
        return subprocess.CompletedProcess(cmd, 0, json.dumps([{"jobs": jobs}]), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    reader = make_gh_ci_reader(gh_bin="/opt/gh", github_repo="owner/repo")
    rerunner = make_gh_ci_rerunner(gh_bin="/opt/gh", github_repo="owner/repo")

    def run_step() -> PublishResult:
        with world.store() as store:
            return step_publish_pipeline(
                store,
                repo_clone=world.clone,
                worktrees_dir=world.config.state_dir / "worktrees",
                state_dir=world.config.state_dir,
                ci_reader=reader,
                ci_rerunner=rerunner,
                advance_release=False,
                now_utc=world.clock[0],
            )

    res1 = run_step()
    assert (res1.status, res1.candidate_state, res1.detail) == (
        "ci_waiting",
        "pushed",
        "ci_rerun_requested",
    )
    assert seen_flag_before_post == [True]
    assert row(world, 1)["state"] == "pushed"
    assert row(world, 1)["ci_status"] == "pending"

    res2 = run_step()
    assert (res2.status, res2.candidate_state) == ("ci_waiting", "pushed")

    phase["step"] = "pass2"
    res3 = run_step()
    assert res3.status == "merged"
    assert main_sha(world) == cand_sha
    posts = [c for c in calls if "--method" in c and "POST" in c]
    assert posts == [
        [
            "/opt/gh",
            "api",
            "--method",
            "POST",
            "repos/owner/repo/actions/runs/101/rerun-failed-jobs",
        ]
    ]


def test_candidate_second_ci_failure_is_final(world: World) -> None:
    _, cand_sha = enqueue(world, branch="improvement/fail2", finding="fnd_fail2")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    reruns: list[tuple[str, int]] = []

    def record_rerun(sha: str, rid: int) -> bool:
        reruns.append((sha, rid))
        return True

    fail_ci = CiCheckResult(
        "failed",
        "workflow_failed:failure",
        run_id=55,
        run_attempt=1,
        conclusion="failure",
    )
    with world.store() as store:
        res1 = step_publish_pipeline(
            store,
            repo_clone=world.clone,
            worktrees_dir=world.config.state_dir / "worktrees",
            state_dir=world.config.state_dir,
            ci_reader=lambda _sha: fail_ci,
            ci_rerunner=record_rerun,
            advance_release=False,
            now_utc=world.clock[0],
        )
    assert (res1.status, res1.candidate_state, res1.detail) == (
        "ci_waiting",
        "pushed",
        "ci_rerun_requested",
    )
    assert reruns == [(cand_sha, 55)]

    fail_attempt_2 = CiCheckResult(
        "failed",
        "workflow_failed:failure",
        run_id=55,
        run_attempt=2,
        conclusion="failure",
    )
    with world.store() as store:
        res2 = step_publish_pipeline(
            store,
            repo_clone=world.clone,
            worktrees_dir=world.config.state_dir / "worktrees",
            state_dir=world.config.state_dir,
            ci_reader=lambda _sha: fail_attempt_2,
            ci_rerunner=record_rerun,
            advance_release=False,
            now_utc=world.clock[0],
        )
    assert res2.status == "ci_failed"
    assert row(world, 1)["state"] == "ci_failed"
    assert reruns == [(cand_sha, 55)]


def test_rerun_request_returning_false_falls_through_to_ci_failed(world: World) -> None:
    _, cand_sha = enqueue(world, branch="improvement/false-rerun", finding="fnd_false_rerun")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    reruns: list[tuple[str, int]] = []

    def failing_rerunner(sha: str, rid: int) -> bool:
        reruns.append((sha, rid))
        return False

    fail_ci = CiCheckResult(
        "failed",
        "workflow_failed:failure",
        run_id=87,
        run_attempt=1,
        conclusion="failure",
    )
    with world.store() as store:
        res = step_publish_pipeline(
            store,
            repo_clone=world.clone,
            worktrees_dir=world.config.state_dir / "worktrees",
            state_dir=world.config.state_dir,
            ci_reader=lambda _sha: fail_ci,
            ci_rerunner=failing_rerunner,
            advance_release=False,
            now_utc=world.clock[0],
        )
    assert res.status == "ci_failed"
    assert row(world, 1)["state"] == "ci_failed"
    assert reruns == [(cand_sha, 87)]


def test_rerun_crash_never_retries_and_falls_through(world: World) -> None:
    enqueue(world, branch="improvement/crash-rerun", finding="fnd_crash_rerun")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    fail_ci = CiCheckResult(
        "failed",
        "workflow_failed:failure",
        run_id=88,
        run_attempt=1,
        conclusion="failure",
    )
    attempts = 0

    def exploding_rerunner(sha: str, rid: int) -> bool:
        nonlocal attempts
        attempts += 1
        with world.store() as store:
            assert store.get_flag(f"ci_rerun_{sha}", None) is not None
        raise RuntimeError("simulated crash")

    with world.store() as store:
        res1 = step_publish_pipeline(
            store,
            repo_clone=world.clone,
            worktrees_dir=world.config.state_dir / "worktrees",
            state_dir=world.config.state_dir,
            ci_reader=lambda _sha: fail_ci,
            ci_rerunner=exploding_rerunner,
            advance_release=False,
            now_utc=world.clock[0],
        )
    assert res1.status == "ci_failed"
    assert attempts == 1

    # Even if candidate is back in pushed after a crash, flag blocks a second request.
    with world.store() as store:
        with store.transaction() as conn:
            conn.execute("UPDATE candidates SET state = 'pushed' WHERE id = 1")
        res2 = step_publish_pipeline(
            store,
            repo_clone=world.clone,
            worktrees_dir=world.config.state_dir / "worktrees",
            state_dir=world.config.state_dir,
            ci_reader=lambda _sha: fail_ci,
            ci_rerunner=exploding_rerunner,
            advance_release=False,
            now_utc=world.clock[0],
        )
    assert res2.status == "ci_failed"
    assert attempts == 1


@pytest.mark.parametrize("case", ["cancelled", "skipped", "timed_out", "paused", "disabled"])
def test_rerun_skipped_for_non_failure_conclusions_and_halts(world: World, case: str) -> None:
    _, cand_sha = enqueue(world, branch=f"improvement/skip-{case}", finding=f"fnd_skip_{case}")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    reruns: list[tuple[str, int]] = []

    def record_rerun(sha: str, rid: int) -> bool:
        reruns.append((sha, rid))
        return True

    conclusion = "failure" if case in ("paused", "disabled") else case

    def ci_reader(_sha: str) -> CiCheckResult:
        if case == "paused":
            (world.config.state_dir / "PAUSE_EDITS").write_text("pause\n")
        elif case == "disabled":
            with world.store() as store:
                store.set_disabled(True)
        return CiCheckResult(
            "failed",
            f"workflow_failed:{conclusion}",
            run_id=91,
            run_attempt=1,
            conclusion=conclusion,
        )

    with world.store() as store:
        res = step_publish_pipeline(
            store,
            repo_clone=world.clone,
            worktrees_dir=world.config.state_dir / "worktrees",
            state_dir=world.config.state_dir,
            ci_reader=ci_reader,
            ci_rerunner=record_rerun,
            advance_release=False,
            now_utc=world.clock[0],
        )
    assert res.status == "ci_failed"
    assert reruns == []
    with world.store() as store:
        assert store.get_flag(f"ci_rerun_{cand_sha}", None) is None


def test_release_scan_reruns_failed_commit_once_and_treats_it_as_pending(world: World) -> None:
    first_sha = push_main(world, LEARNED, "FIRST = 1\n")
    reruns: list[tuple[str, int]] = []
    state = {"mode": "fail1"}

    def ci_reader(sha: str) -> CiCheckResult:
        if sha != first_sha:
            return CiCheckResult("failed", "workflow_failed:failure")
        if state["mode"] == "fail1":
            return CiCheckResult(
                "failed",
                "workflow_failed:failure",
                run_id=202,
                run_attempt=1,
                conclusion="failure",
            )
        if state["mode"] == "pending2":
            return CiCheckResult("pending", "workflow_pending")
        if state["mode"] == "fail2":
            return CiCheckResult(
                "failed",
                "workflow_failed:failure",
                run_id=202,
                run_attempt=2,
                conclusion="failure",
            )
        return CiCheckResult("success", "ok")

    def rerunner(sha: str, rid: int) -> bool:
        reruns.append((sha, rid))
        return True

    with world.store() as store:
        assert advance_release_branch(
            store,
            repo_clone=world.clone,
            ci_reader=ci_reader,
            ci_rerunner=rerunner,
            state_dir=world.config.state_dir,
        ) == ("no_green_commit", None)
    assert reruns == [(first_sha, 202)]

    state["mode"] = "pending2"
    with world.store() as store:
        assert advance_release_branch(
            store,
            repo_clone=world.clone,
            ci_reader=ci_reader,
            ci_rerunner=rerunner,
            state_dir=world.config.state_dir,
        ) == ("no_green_commit", None)

    state["mode"] = "fail2"
    with world.store() as store:
        assert advance_release_branch(
            store,
            repo_clone=world.clone,
            ci_reader=ci_reader,
            ci_rerunner=rerunner,
            state_dir=world.config.state_dir,
        ) == ("no_green_commit", None)
    assert reruns == [(first_sha, 202)]

    state["mode"] = "pass2"
    with world.store() as store:
        assert advance_release_branch(
            store,
            repo_clone=world.clone,
            ci_reader=ci_reader,
            ci_rerunner=rerunner,
            state_dir=world.config.state_dir,
        ) == ("created", first_sha)


def test_run_cycle_wires_gh_rerunner_when_using_default_reader(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cand_sha = enqueue(world, branch="improvement/wired-rerun", finding="fnd_wired_rerun")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    posts: list[list[str]] = []
    real_run = subprocess.run

    def fake_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if not (isinstance(cmd, list) and cmd and cmd[0] == "/opt/gh"):
            return real_run(cmd, *args, **kwargs)
        if "--method" in cmd and "POST" in cmd:
            posts.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, "{}", "")
        endpoint = cmd[-1]
        if "/actions/runs?" in endpoint:
            run = workflow_run(
                sha=cand_sha,
                run_id=303,
                run_attempt=1,
                status="completed",
                conclusion="failure",
            )
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"workflow_runs": [run]}]), "")
        return subprocess.CompletedProcess(cmd, 0, json.dumps([{"workflow_runs": []}]), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = run_cycle(
        replace(
            world.config,
            enable_publish=True,
            gh_bin="/opt/gh",
            github_repo="owner/repo",
        ),
        now_utc=world.clock[0],
    )
    assert result.publish_status == "ci_waiting"
    assert row(world, 1)["state"] == "pushed"
    assert posts == [
        [
            "/opt/gh",
            "api",
            "--method",
            "POST",
            "repos/owner/repo/actions/runs/303/rerun-failed-jobs",
        ]
    ]


# --- second review: merge attribution and empty leftover worktree -----------------


@pytest.mark.parametrize("race", ["up_to_date", "rejected"])
def test_person_merging_same_commit_during_push_is_held_not_credited(
    world: World, monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    _, cand_sha = enqueue(
        world,
        write(f"src/deskagent/learning/race_{race}.py", "RACE = 1\n"),
        branch=f"improvement/race-{race}",
        finding=f"fnd_race_{race}",
    )
    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "pushed"

    landed = False
    real_run = subprocess.run

    def race_run(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal landed
        if (
            not landed
            and isinstance(cmd, list)
            and "push" in cmd
            and cmd[-1] == f"{cand_sha}:refs/heads/main"
        ):
            landed = True
            # Person pushes the exact same commit to main (and optionally one commit on top).
            git(world.clone, "push", "-q", "origin", f"{cand_sha}:refs/heads/main")
            if race == "rejected":
                other = world.root / "person-top"
                git(world.root, "clone", "-q", str(world.remote), str(other))
                (other / "src/deskagent/learning/top.py").write_text("TOP = 1\n")
                git(other, "add", ".")
                git(other, "config", "user.name", "Person")
                git(other, "config", "user.email", "person@example.invalid")
                git(other, "commit", "-q", "-m", "person commit on top")
                git(other, "push", "-q", "origin", "main")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", race_run)
    res = step(world, ci, advance_release=False)
    assert landed is True
    assert res.status == "held"
    assert res.detail == "landed_outside_loop"
    cand = row(world, 1)
    assert (cand["state"], cand["hold_reason"]) == ("held", "landed_outside_loop")
    assert cand["merged_sha"] is None


def test_pending_merge_intent_without_push_confirmation_holds_as_outside(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cand_sha = enqueue(
        world,
        write("src/deskagent/learning/unconfirmed.py", "U = 1\n"),
        branch="improvement/unconfirmed",
        finding="fnd_unconfirmed",
    )
    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "pushed"

    # Crash after saving pre-push intent (before durable pushed_updated confirmation).
    with monkeypatch.context() as patch:
        patch.setattr(publish, "_mark_merge_intent_pushed", crash)
        with pytest.raises(Crash):
            step(world, ci, advance_release=False)
    assert main_sha(world) == cand_sha
    assert row(world, 1)["state"] == "pushed"

    # Without durable confirmation that the loop's push updated main, mark landed outside.
    res = step(world, ci, advance_release=False)
    assert res.status == "held"
    assert res.detail == "landed_outside_loop"
    cand = row(world, 1)
    assert (cand["state"], cand["hold_reason"]) == ("held", "landed_outside_loop")
    assert cand["merged_sha"] is None


def test_merge_push_with_unknown_porcelain_output_holds_as_outside(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, cand_sha = enqueue(
        world,
        write("src/deskagent/learning/unknown_porcelain.py", "P = 1\n"),
        branch="improvement/unknown-porcelain",
        finding="fnd_unknown_porcelain",
    )
    ci = FakeCi()
    assert step(world, ci, advance_release=False).status == "pushed"

    real_run = subprocess.run

    def silent_push(cmd: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(cmd, list) and "push" in cmd and cmd[-1] == f"{cand_sha}:refs/heads/main":
            return subprocess.CompletedProcess(cmd, 0, b"", b"")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", silent_push)
    res = step(world, ci, advance_release=False)
    assert res.status == "held"
    assert res.detail == "landed_outside_loop"
    assert row(world, 1)["merged_sha"] is None


def test_cleanup_removes_only_empty_unowned_loop_worktree_dirs(world: World) -> None:
    from deskagent.improvement.loop import _cleanup_orphan_candidate_artifacts

    wt_root = world.config.state_dir / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    enqueue(world, branch="improvement/20270102-cccccccc", finding="fnd_owned")

    empty_unowned = wt_root / "wt-aaaaaaaa"
    empty_unowned.mkdir()
    nonempty_unowned = wt_root / "wt-bbbbbbbb"
    nonempty_unowned.mkdir()
    (nonempty_unowned / "keep.txt").write_text("data\n")
    empty_owned = wt_root / "wt-cccccccc"
    empty_owned.mkdir()
    bad_name = wt_root / "wt-nothex"
    bad_name.mkdir()
    other_dir = wt_root / "other-dir"
    other_dir.mkdir()
    outside = world.root / "outside-empty"
    outside.mkdir()
    symlink_wt = wt_root / "wt-dddddddd"
    symlink_wt.symlink_to(outside)
    nested = wt_root / "sub" / "wt-eeeeeeee"
    nested.mkdir(parents=True)

    with world.store() as store:
        _cleanup_orphan_candidate_artifacts(
            store,
            repo_clone=world.clone,
            worktrees_dir=wt_root,
            state_dir=world.config.state_dir,
        )

    assert not empty_unowned.exists()
    assert nonempty_unowned.is_dir()
    assert empty_owned.is_dir()
    assert bad_name.is_dir()
    assert other_dir.is_dir()
    assert symlink_wt.is_symlink()
    assert outside.is_dir()
    assert nested.is_dir()


# --- CI re-run stale attempt grace and timeout restart ----------------------------


def test_stale_failed_attempt_waits_up_to_30m_then_fails(world: World) -> None:
    _, cand_sha = enqueue(world, branch="improvement/stale-grace", finding="fnd_stale_grace")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    reruns: list[tuple[str, int]] = []

    def record_rerun(sha: str, rid: int) -> bool:
        reruns.append((sha, rid))
        return True

    stale_fail = CiCheckResult(
        "failed",
        "workflow_failed:failure",
        run_id=401,
        run_attempt=1,
        conclusion="failure",
    )

    def run_step() -> PublishResult:
        with world.store() as store:
            return step_publish_pipeline(
                store,
                repo_clone=world.clone,
                worktrees_dir=world.config.state_dir / "worktrees",
                state_dir=world.config.state_dir,
                ci_reader=lambda _sha: stale_fail,
                ci_rerunner=record_rerun,
                advance_release=False,
                now_utc=world.clock[0],
            )

    res1 = run_step()
    assert (res1.status, res1.candidate_state, res1.detail) == (
        "ci_waiting",
        "pushed",
        "ci_rerun_requested",
    )
    assert reruns == [(cand_sha, 401)]

    # Five minutes later GitHub still shows attempt 1 failed -> stay pending, no second rerun.
    world.clock[0] += timedelta(minutes=5)
    res2 = run_step()
    assert (res2.status, res2.candidate_state, res2.detail) == (
        "ci_waiting",
        "pushed",
        "ci_rerun_pending",
    )
    assert row(world, 1)["state"] == "pushed"
    assert row(world, 1)["ci_status"] == "pending"
    assert reruns == [(cand_sha, 401)]

    # At 29 minutes it is still within the 30-minute grace period.
    world.clock[0] += timedelta(minutes=24)
    res3 = run_step()
    assert (res3.status, res3.candidate_state, res3.detail) == (
        "ci_waiting",
        "pushed",
        "ci_rerun_pending",
    )
    assert reruns == [(cand_sha, 401)]

    # At 30 minutes the grace period expires and the failure becomes final.
    world.clock[0] += timedelta(minutes=1)
    res4 = run_step()
    assert (res4.status, res4.candidate_state) == ("ci_failed", "ci_failed")
    assert reruns == [(cand_sha, 401)]


def test_stale_failed_attempt_recovers_when_new_attempt_succeeds(world: World) -> None:
    _, cand_sha = enqueue(world, branch="improvement/stale-recover", finding="fnd_stale_recover")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    reruns: list[tuple[str, int]] = []
    mode = {"state": "fail1"}

    def ci_reader(_sha: str) -> CiCheckResult:
        if mode["state"] == "fail1":
            return CiCheckResult(
                "failed",
                "workflow_failed:failure",
                run_id=402,
                run_attempt=1,
                conclusion="failure",
            )
        return CiCheckResult("success", "ok")

    def record_rerun(sha: str, rid: int) -> bool:
        reruns.append((sha, rid))
        return True

    def run_step() -> PublishResult:
        with world.store() as store:
            return step_publish_pipeline(
                store,
                repo_clone=world.clone,
                worktrees_dir=world.config.state_dir / "worktrees",
                state_dir=world.config.state_dir,
                ci_reader=ci_reader,
                ci_rerunner=record_rerun,
                advance_release=False,
                now_utc=world.clock[0],
            )

    assert run_step().detail == "ci_rerun_requested"
    world.clock[0] += timedelta(minutes=2)
    assert run_step().detail == "ci_rerun_pending"
    mode["state"] = "pass2"
    world.clock[0] += timedelta(minutes=3)
    res = run_step()
    assert res.status == "merged"
    assert main_sha(world) == cand_sha
    assert reruns == [(cand_sha, 402)]


@pytest.mark.parametrize("new_run_id,new_attempt", [(403, 2), (999, 1)], ids=["attempt2", "newrun"])
def test_newer_attempt_or_run_fails_immediately_inside_grace(
    world: World, new_run_id: int, new_attempt: int
) -> None:
    enqueue(
        world,
        branch=f"improvement/new-{new_run_id}-{new_attempt}",
        finding=f"fnd_new_{new_run_id}_{new_attempt}",
    )
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    current = {
        "ci": CiCheckResult(
            "failed",
            "workflow_failed:failure",
            run_id=403,
            run_attempt=1,
            conclusion="failure",
        )
    }

    def run_step() -> PublishResult:
        with world.store() as store:
            return step_publish_pipeline(
                store,
                repo_clone=world.clone,
                worktrees_dir=world.config.state_dir / "worktrees",
                state_dir=world.config.state_dir,
                ci_reader=lambda _sha: current["ci"],
                ci_rerunner=lambda _sha, _rid: True,
                advance_release=False,
                now_utc=world.clock[0],
            )

    assert run_step().detail == "ci_rerun_requested"
    world.clock[0] += timedelta(minutes=5)
    current["ci"] = CiCheckResult(
        "failed",
        "workflow_failed:failure",
        run_id=new_run_id,
        run_attempt=new_attempt,
        conclusion="failure",
    )
    res = run_step()
    assert (res.status, res.candidate_state) == ("ci_failed", "ci_failed")


def test_ci_timeout_restarts_at_rerun_request(world: World) -> None:
    _, cand_sha = enqueue(world, branch="improvement/timeout-reset", finding="fnd_timeout_reset")
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    # Attempt 1 fails 2h50m after push; rerun is requested at t=2h50m.
    world.clock[0] += timedelta(hours=2, minutes=50)
    current = {
        "ci": CiCheckResult(
            "failed",
            "workflow_failed:failure",
            run_id=404,
            run_attempt=1,
            conclusion="failure",
        )
    }
    reruns: list[tuple[str, int]] = []

    def record_rerun(sha: str, rid: int) -> bool:
        reruns.append((sha, rid))
        return True

    def run_step() -> PublishResult:
        with world.store() as store:
            return step_publish_pipeline(
                store,
                repo_clone=world.clone,
                worktrees_dir=world.config.state_dir / "worktrees",
                state_dir=world.config.state_dir,
                ci_reader=lambda _sha: current["ci"],
                ci_rerunner=record_rerun,
                advance_release=False,
                now_utc=world.clock[0],
            )

    assert run_step().detail == "ci_rerun_requested"
    assert reruns == [(cand_sha, 404)]

    # At 3h15m after push (25m after rerun request), still waiting on stale attempt 1.
    world.clock[0] += timedelta(minutes=25)
    assert run_step().detail == "ci_rerun_pending"

    # Attempt 2 starts and runs past the original 3h push deadline (2h59m after rerun request).
    current["ci"] = CiCheckResult("pending", "workflow_pending")
    world.clock[0] += timedelta(hours=2, minutes=34)
    res_still = run_step()
    assert (res_still.status, res_still.candidate_state) == ("ci_waiting", "pushed")

    # At 3h after the rerun request, CI times out.
    world.clock[0] += timedelta(minutes=1)
    res_to = run_step()
    assert (res_to.status, res_to.candidate_state) == ("ci_failed", "ci_failed")
    assert row(world, 1)["ci_status"] == "timeout"


def test_failed_rerun_request_stays_final_immediately(world: World) -> None:
    _, cand_sha = enqueue(world, branch="improvement/req-fail-now", finding="fnd_req_fail_now")
    pushed_at = world.clock[0]
    assert step(world, FakeCi("pending"), advance_release=False).status == "pushed"

    stale_fail = CiCheckResult(
        "failed",
        "workflow_failed:failure",
        run_id=405,
        run_attempt=1,
        conclusion="failure",
    )

    def run_step() -> PublishResult:
        with world.store() as store:
            return step_publish_pipeline(
                store,
                repo_clone=world.clone,
                worktrees_dir=world.config.state_dir / "worktrees",
                state_dir=world.config.state_dir,
                ci_reader=lambda _sha: stale_fail,
                ci_rerunner=lambda _sha, _rid: False,
                advance_release=False,
                now_utc=world.clock[0],
            )

    res1 = run_step()
    assert res1.status == "ci_failed"

    # Even 5 minutes later (and if re-queued to pushed), failed request does not wait or reset timeout.
    world.clock[0] += timedelta(minutes=5)
    with world.store() as store:
        with store.transaction() as conn:
            conn.execute("UPDATE candidates SET state = 'pushed' WHERE id = 1")
        assert publish._ci_timeout_anchor(store, cand_sha, pushed_at=pushed_at) == pushed_at
    assert run_step().status == "ci_failed"


def test_release_scan_treats_stale_failed_attempt_as_pending_for_30m(world: World) -> None:
    first_sha = push_main(world, LEARNED, "FIRST = 1\n")
    reruns: list[tuple[str, int]] = []
    stale_fail = CiCheckResult(
        "failed",
        "workflow_failed:failure",
        run_id=406,
        run_attempt=1,
        conclusion="failure",
    )

    def rerunner(sha: str, rid: int) -> bool:
        reruns.append((sha, rid))
        return True

    def ci_reader(sha: str) -> CiCheckResult:
        return stale_fail if sha == first_sha else CiCheckResult("failed", "workflow_failed")

    with world.store() as store:
        assert advance_release_branch(
            store,
            repo_clone=world.clone,
            ci_reader=ci_reader,
            ci_rerunner=rerunner,
            state_dir=world.config.state_dir,
            now_utc=world.clock[0],
        ) == ("no_green_commit", None)
    assert reruns == [(first_sha, 406)]

    world.clock[0] += timedelta(minutes=10)
    with world.store() as store:
        assert (
            publish._maybe_rerun_failed_ci(
                store,
                sha=first_sha,
                ci=stale_fail,
                state_dir=world.config.state_dir,
                ci_rerunner=rerunner,
                now_utc=world.clock[0],
            )
            == "pending"
        )
        assert advance_release_branch(
            store,
            repo_clone=world.clone,
            ci_reader=ci_reader,
            ci_rerunner=rerunner,
            state_dir=world.config.state_dir,
            now_utc=world.clock[0],
        ) == ("no_green_commit", None)
    assert reruns == [(first_sha, 406)]

    world.clock[0] += timedelta(minutes=20)
    with world.store() as store:
        assert (
            publish._maybe_rerun_failed_ci(
                store,
                sha=first_sha,
                ci=stale_fail,
                state_dir=world.config.state_dir,
                ci_rerunner=rerunner,
                now_utc=world.clock[0],
            )
            == "final"
        )
        assert advance_release_branch(
            store,
            repo_clone=world.clone,
            ci_reader=ci_reader,
            ci_rerunner=rerunner,
            state_dir=world.config.state_dir,
            now_utc=world.clock[0],
        ) == ("no_green_commit", None)
    assert reruns == [(first_sha, 406)]
