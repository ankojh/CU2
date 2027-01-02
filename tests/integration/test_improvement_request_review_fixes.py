"""Regression tests for the 10 SI-4 independent review findings."""

from __future__ import annotations

import json
import stat
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from deskagent.improvement import loop, publish
from deskagent.improvement.handoff import (
    MAX_REQUEST_FILE_BYTES,
    QUARANTINE_DIR_NAME,
    REQUEST_FORMAT_V1,
    expire_open_requests,
    list_requests,
    read_request_file,
    reconcile_submitted_requests,
    reject_request,
    requests_summary,
    submit_result,
    trusted_repo_clone,
)
from deskagent.improvement.loop import (
    REQUESTED_EDIT_PREFIXES,
    REQUESTED_MAX_DIFF_LINES,
    REQUESTED_MAX_FILES,
    ProposalValidationError,
    check_candidate_paths,
)
from deskagent.improvement.publish import (
    _check_requested_diff_safety,
    _check_requested_file_privacy,
    _effective_limits,
    check_merge_gate,
    enqueue_candidate,
)

from .test_improvement_loop import World, clock, git, isolated_git, world
from .test_improvement_publish import FakeCi, main_sha, push_main, remote_ref, rows, step, write
from .test_improvement_requests import (
    FIX,
    REV,
    Webhook,
    actions,
    gate,
    insert_reverted,
    no_fix_cycle,
    open_request,
    profile_lookup,
    record,
    records,
    reject,
    run_cli,
    seed,
    submit,
    webhook,
)

__all__ = ["clock", "isolated_git", "webhook", "world"]  # re-exported pytest fixtures


def _local_commit(
    w: World,
    change: Any,
    *,
    base: str | None = None,
    name: str = "A",
    email: str = "a@local.invalid",
    message: str = "Tighten helper",
    repo_dir: Path | None = None,
) -> tuple[Path, str]:
    repo = repo_dir or (w.root / "local-agent")
    if not repo.exists():
        git(w.root, "clone", "-q", str(w.remote), str(repo))
    git(repo, "fetch", "-q", "origin")
    git(repo, "checkout", "-q", "-B", "work", base or main_sha(w))
    change(repo)
    git(repo, "add", "-A")
    git(repo, "-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-qm", message)
    return repo, git(repo, "rev-parse", "HEAD")


# --- 1. Explicit allowlist and "needs a person" -------------------------------------


def test_requested_allowlist_is_explicit_files_only() -> None:
    assert REQUESTED_EDIT_PREFIXES == (
        "src/deskagent/learning/normalize.py",
        "src/deskagent/improvement/cache_config.json",
    )
    for excluded in (
        "mac/DeskAgent/DrawGeometry.swift",
        "src/deskagent/drivers/desktop/frames.py",
        "src/deskagent/runtime/executor.py",
        "mac/DeskAgent/DrawEngine.swift",
        "mac/DeskAgent/PromptAgent.swift",
        "mac/DeskAgent/SceneReader.swift",
        "mac/DeskAgent/VisualCrop.swift",
        "mac/DeskAgent/FrontWindow.swift",
        "mac/DeskAgent/ControlGrounding.swift",
        "mac/DeskAgent/ModelRouter.swift",
    ):
        with pytest.raises(ProposalValidationError, match="allowlist"):
            check_candidate_paths(excluded, allowed_prefixes=REQUESTED_EDIT_PREFIXES)


def test_unallowlisted_finding_gets_no_request_and_shows_needs_a_person(
    world: World, webhook: Webhook
) -> None:
    actions(world, ("click",))
    result = no_fix_cycle(world)
    assert webhook.calls == []
    assert records(world) == []
    evidence = json.loads(Path(str(result.evidence_path)).read_text())
    markdown = Path(str(result.digest_path)).read_text()
    assert evidence["issues"]
    assert all(i["needs_person"] is True for i in evidence["issues"])
    assert "needs a person" in markdown


# --- 2. No tests from requested code without a person -------------------------------


def test_requested_code_refuses_any_tests_file(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    harmless = "def test_ok():\n    assert True\n"
    ok, reason = gate(world, write("tests/unit/test_harmless.py", harmless))
    assert not ok and reason.startswith("disallowed_path:"), (ok, reason)

    rid = open_request(world)
    repo, sha = _local_commit(world, write("tests/unit/test_harmless.py", harmless))
    code, out = submit(world, capsys, rid, sha, repo=repo)
    assert (code, out["error"]) == (2, "gate_failed"), out
    assert "disallowed_path" in out["reason"], out
    assert rows(world) == []
    assert git(world.clone, "branch", "--list", f"improvement/req-{rid}") == ""


@pytest.mark.parametrize(
    "path",
    [
        "tests/unit/helper.py",
        "tests/fixtures/data.py",
        "tests/desktop/fixture.swift",
    ],
)
def test_non_test_file_paths_blocked_even_with_allow_test_additions(path: str) -> None:
    with pytest.raises(ProposalValidationError):
        check_candidate_paths(
            path,
            allowed_prefixes=REQUESTED_EDIT_PREFIXES,
            allow_test_additions=True,
        )


def test_effective_limits_clamps_wider_stored_requested_code_row(world: World) -> None:
    base = main_sha(world)
    repo, sha = _local_commit(world, write("mac/DeskAgent/DrawGeometry.swift", "let x = 1\n"))
    git(world.clone, "fetch", "-q", str(repo), f"{sha}:refs/heads/improvement/req-old")
    with world.store() as store:
        cid = enqueue_candidate(
            store,
            finding_id="fnd_old_wide",
            base_sha=base,
            candidate_sha=sha,
            branch_name="improvement/req-old",
            allowed_prefixes=("src/deskagent/", "mac/DeskAgent/"),
            max_files=50,
            max_diff_lines=5000,
            requested_code=True,
        )
        stored = store.conn.execute("SELECT * FROM candidates WHERE id = ?", (cid,)).fetchone()
        prefixes, max_files, max_diff_lines, req = _effective_limits(
            stored,
            default_prefixes=("src/deskagent/",),
            default_max_files=100,
            default_max_diff_lines=10000,
        )
        assert req is True
        assert prefixes == REQUESTED_EDIT_PREFIXES
        assert max_files == REQUESTED_MAX_FILES
        assert max_diff_lines == REQUESTED_MAX_DIFF_LINES

    res = step(world, FakeCi())
    assert res.status == "held", res
    assert remote_ref(world, "improvement/req-old") is None


def test_effective_limits_keeps_narrow_stored_requested_code_row(world: World) -> None:
    base = main_sha(world)
    with world.store() as store:
        cid = enqueue_candidate(
            store,
            finding_id="fnd_narrow",
            base_sha=base,
            candidate_sha=base,
            branch_name="improvement/req-narrow",
            allowed_prefixes=(
                "src/deskagent/learning/normalize.py",
                "src/deskagent/drivers/desktop/frames.py",
            ),
            max_files=3,
            max_diff_lines=40,
            requested_code=True,
        )
        stored = store.conn.execute("SELECT * FROM candidates WHERE id = ?", (cid,)).fetchone()
        prefixes, max_files, max_diff_lines, req = _effective_limits(
            stored,
            default_prefixes=REQUESTED_EDIT_PREFIXES,
            default_max_files=REQUESTED_MAX_FILES,
            default_max_diff_lines=REQUESTED_MAX_DIFF_LINES,
        )
        assert (req, prefixes, max_files, max_diff_lines) == (
            True,
            ("src/deskagent/learning/normalize.py",),
            3,
            40,
        )


def test_revert_of_previously_merged_removed_allowlist_file_still_works(world: World) -> None:
    base = main_sha(world)
    git(world.seed, "fetch", "-q", "origin")
    git(world.seed, "checkout", "-q", "-B", "old-geom", base)
    write("mac/DeskAgent/DrawGeometry.swift", "let x = 1\n")(world.seed)
    git(world.seed, "add", "-A")
    git(
        world.seed,
        "-c",
        "user.name=A",
        "-c",
        "user.email=a@local.invalid",
        "commit",
        "-qm",
        "Legacy geometry change",
    )
    sha = git(world.seed, "rev-parse", "HEAD")
    git(world.seed, "push", "-q", "origin", f"{sha}:refs/heads/main")
    git(world.clone, "fetch", "-q", "origin")
    with world.store() as store:
        cid = enqueue_candidate(
            store,
            finding_id="fnd_geom",
            base_sha=base,
            candidate_sha=sha,
            branch_name="improvement/req-geom",
            allowed_prefixes=("src/deskagent/", "mac/DeskAgent/"),
            requested_code=True,
        )
        store.conn.execute(
            "UPDATE candidates SET state = 'regressed', merged_sha = ?, release_rev = ?"
            " WHERE id = ?",
            (sha, sha, cid),
        )
    ci = FakeCi()
    assert step(world, ci).status == "pushed"
    assert step(world, ci).status == "merged"
    assert [r["state"] for r in rows(world)] == ["reverted", "merged"]


# --- 3. Local-only submission + broader privacy scan --------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "contact = 'alice@gmail.com'\n",
        "path = '/Users/alice/notes.txt'\n",
        "path = '/home/alice/notes.txt'\n",
        "path = r'C:\\Users\\alice\\notes.txt'\n",
        "host = '10.0.0.5'\n",
        "host = '8.8.8.8'\n",
        "host = '2001:4860:4860::8888'\n",
        "host = 'macbook.local'\n",
        "host = 'box.internal'\n",
        "host = 'node.ts.net'\n",
        "key = 'sk-abcdef123456'\n",
        "key = 'ghp_1234567890abcdef'\n",
        "url = 'https://private.corp.org/api'\n",
    ],
)
def test_privacy_scan_holds_sensitive_added_lines(world: World, line: str) -> None:
    ok, reason = gate(world, write(FIX, line))
    assert not ok and reason.startswith("sensitive_added_line:"), (ok, reason)


def test_privacy_scan_allows_synthetic_examples(world: World) -> None:
    content = (
        "EMAIL = 'user@example.com'\n"
        "URL = 'https://example.org/docs'\n"
        "IP4 = '192.0.2.10'\n"
        "LOOP = '127.0.0.1'\n"
        "IP6 = '2001:db8::1'\n"
    )
    assert gate(world, write(FIX, content)) == (True, "ok")


def test_privacy_scan_holds_sensitive_filename_and_author(world: World) -> None:
    base = main_sha(world)
    repo_p, sha_p = _local_commit(world, write("src/mac.local/a.py", "X = 1\n"))
    git(world.clone, "fetch", "-q", str(repo_p), f"{sha_p}:refs/cu2-test/path")
    ok_name, r_name = _check_requested_file_privacy(world.clone, base, sha_p, "src/mac.local/a.py")
    assert not ok_name and r_name.startswith("sensitive_file_path:"), r_name
    ok_test, r_test = gate(
        world, write("tests/mac.local/test_a.py", "def test_a():\n    assert True\n")
    )
    assert not ok_test and r_test.startswith("disallowed_path:"), r_test

    base = main_sha(world)
    repo, sha = _local_commit(world, write(FIX, "X = 1\n"), email="alice@gmail.com")
    git(world.clone, "fetch", "-q", str(repo), f"{sha}:refs/cu2-test/author")
    ok_email, r_email = check_merge_gate(
        world.clone, base, sha, allowed_prefixes=REQUESTED_EDIT_PREFIXES, requested_code=True
    )
    assert (ok_email, r_email) == (False, "sensitive_commit_author")

    repo2, sha2 = _local_commit(world, write(FIX, "Y = 1\n"), name="host.internal")
    git(world.clone, "fetch", "-q", str(repo2), f"{sha2}:refs/cu2-test/author2")
    ok_an, r_an = check_merge_gate(
        world.clone, base, sha2, allowed_prefixes=REQUESTED_EDIT_PREFIXES, requested_code=True
    )
    assert (ok_an, r_an) == (False, "sensitive_commit_author")


def test_failed_submission_leaves_no_remote_or_local_branch_or_row(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    repo, sha = _local_commit(world, write(FIX, "LEAK = 'alice@gmail.com'\n"))
    code, out = submit(world, capsys, rid, sha, repo=repo)
    assert (code, out["error"]) == (2, "gate_failed")
    assert rows(world) == []
    assert remote_ref(world, f"improvement/req-{rid}") is None
    assert git(world.clone, "branch", "--list", f"improvement/req-{rid}") == ""
    assert git(world.clone, "for-each-ref", f"refs/cu2-requests/req-{rid}") == ""


# --- 4. Exactly one commit on request base or current main --------------------------


def test_multi_commit_stack_and_merge_commit_are_refused(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    base = main_sha(world)

    repo, first = _local_commit(world, write(FIX, "A = 1\n"), base=base)
    write(FIX, "A = 2\n")(repo)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "second")
    second = git(repo, "rev-parse", "HEAD")

    code, out = submit(world, capsys, rid, second, repo=repo)
    assert (code, out["error"]) == (2, "not_single_commit_on_base"), out

    # Merge commit with 2 parents
    git(repo, "checkout", "-q", "-B", "side", base)
    write("tests/unit/test_m.py", "def test_m():\n    assert 1 == 1\n")(repo)
    git(repo, "add", "-A")
    git(repo, "-c", "user.name=A", "-c", "user.email=a@local.invalid", "commit", "-qm", "side")
    git(
        repo,
        "-c",
        "user.name=A",
        "-c",
        "user.email=a@local.invalid",
        "merge",
        "--no-ff",
        "-qm",
        "merge",
        first,
    )
    merge_sha = git(repo, "rev-parse", "HEAD")
    code, out = submit(world, capsys, rid, merge_sha, repo=repo)
    assert (code, out["error"]) == (2, "not_single_commit"), out
    assert rows(world) == []


# --- 5. Failed reads and unparseable hunks must hold --------------------------------


def test_diff_safety_holds_on_missing_blobs_and_bad_hunk(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(world, {FIX: "A = 1\n"})
    base = main_sha(world)
    _, sha = _local_commit(world, write(FIX, "A = 2\n"), base=base)
    git(world.clone, "fetch", "-q", str(world.root / "local-agent"), f"{sha}:refs/cu2-test/s")

    real_read = publish._read_blob_lines
    monkeypatch.setattr(
        publish,
        "_read_blob_lines",
        lambda repo, rev, rel: None if rev == base else real_read(repo, rev, rel),
    )
    ok, reason = _check_requested_diff_safety(world.clone, base, sha, FIX, status="M")
    assert not ok and reason.startswith("safety_old_blob_unreadable:"), (ok, reason)

    monkeypatch.setattr(
        publish,
        "_read_blob_lines",
        lambda repo, rev, rel: None if rev == sha else real_read(repo, rev, rel),
    )
    ok, reason = _check_requested_diff_safety(world.clone, base, sha, FIX, status="M")
    assert not ok and reason.startswith("safety_new_blob_unreadable:"), (ok, reason)

    monkeypatch.setattr(publish, "_read_blob_lines", real_read)
    real_git = publish._git

    def bad_diff(repo: Path, *args: str, **kwargs: Any) -> Any:
        if args and args[0] == "diff":
            return type("P", (), {"returncode": 0, "stdout": "@@ malformed hunk @@\n+A = 2\n"})()
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(publish, "_git", bad_diff)
    ok, reason = _check_requested_diff_safety(world.clone, base, sha, FIX, status="M")
    assert not ok and reason.startswith("safety_hunk_unparseable:"), (ok, reason)


# --- 6. Crash between DB insert and JSON write --------------------------------------


def test_crash_between_db_and_json_repairs_on_reject_and_submit(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    base = main_sha(world)
    repo, sha = _local_commit(world, write(FIX, "FAST = 1\n"), base=base)
    with world.store() as store:
        cand_id = enqueue_candidate(
            store,
            finding_id=record(world, rid)["finding_id"],
            base_sha=base,
            candidate_sha=sha,
            branch_name=f"improvement/req-{rid}",
            allowed_prefixes=REQUESTED_EDIT_PREFIXES,
            max_files=REQUESTED_MAX_FILES,
            max_diff_lines=REQUESTED_MAX_DIFF_LINES,
            requested_code=True,
            notes=f"req-{rid}",
        )
    # JSON is still "open" simulating a crash right after enqueue_candidate.
    assert record(world, rid)["status"] == "open"

    code, rej = reject(world, capsys, rid)
    assert (code, rej["error"]) == (2, "request_submitted"), rej
    assert record(world, rid)["status"] == "submitted"
    assert record(world, rid)["candidate_id"] == cand_id

    code, sub = submit(world, capsys, rid, sha, repo=repo)
    assert (code, sub["ok"], sub["already_submitted"]) == (0, True, True)

    # Also verify direct reconcile helper repairs a mistakenly rejected record.
    req_path = world.config.state_dir / "requests" / f"{rid}.json"
    damaged = json.loads(req_path.read_text())
    damaged["status"] = "rejected"
    damaged["candidate_id"] = None
    req_path.write_text(json.dumps(damaged))
    with world.store() as store:
        assert reconcile_submitted_requests(world.config.state_dir, store) == [rid]
    assert record(world, rid)["status"] == "submitted"
    assert reject_request(world.config.state_dir, request_id=rid, reason="late")["error"] == (
        "request_submitted"
    )


# --- 7. Undelivered, expired retry after 24h, and ci_failed/held retry --------------


def test_three_failed_deliveries_close_as_undelivered_and_retry_after_24h(
    world: World, webhook: Webhook
) -> None:
    webhook.status = 500
    world.telemetry(source_rev=REV)
    world.telemetry(source_rev=REV)
    assert "improvement_request_deferred" in no_fix_cycle(world).notes
    assert "improvement_request_deferred" in no_fix_cycle(world).notes
    assert "improvement_request_undelivered" in no_fix_cycle(world).notes
    (first,) = records(world)
    assert (first["status"], first["attempts"]) == ("undelivered", 3)

    # Slot is immediately free for another finding!
    webhook.status = 202
    profile_lookup(world, driver_warm=True, runs_count=6)
    assert "improvement_request_sent" in no_fix_cycle(world).notes
    assert sorted(r["status"] for r in records(world)) == ["open", "undelivered"]

    # Same finding stays blocked inside 24h, then gets a NEW id after 24h.
    second = next(r for r in records(world) if r["status"] == "open")["request_id"]
    expire_open_requests(world.config.state_dir, now=world.clock[0] + timedelta(hours=25))
    world.clock[0] += timedelta(hours=23, minutes=59)
    profile_lookup(world, host="bmbp", source_rev=REV)
    assert "improvement_request_sent" not in no_fix_cycle(world).notes

    world.clock[0] += timedelta(minutes=1)
    profile_lookup(world, host="bmbp", source_rev=REV)
    assert "improvement_request_sent" in no_fix_cycle(world).notes
    unknown_reqs = [r for r in records(world) if r["warm_class"] == "unknown"]
    assert len(unknown_reqs) == 2
    assert sorted(r["status"] for r in unknown_reqs) == ["open", "undelivered"]
    assert unknown_reqs[0]["request_id"] != unknown_reqs[1]["request_id"]
    assert second != next(r for r in unknown_reqs if r["status"] == "open")["request_id"]


@pytest.mark.parametrize("state", ["ci_failed", "held"])
def test_ci_failed_or_held_candidate_retries_only_on_newer_build(
    world: World, webhook: Webhook, state: str
) -> None:
    older = main_sha(world)
    prev = push_main(world, "a.txt", "a\n")
    newer = push_main(world, "b.txt", "b\n")
    git(world.clone, "fetch", "-q", "origin")

    world.telemetry(source_rev=prev)
    world.cycle(max_candidates_per_day=0)
    insert_reverted(world, "profile_lookup", prev, state)
    world.telemetry(source_rev=prev)
    no_fix_cycle(world)
    assert webhook.calls == []

    world.telemetry(source_rev=older)
    no_fix_cycle(world)
    assert webhook.calls == []

    world.telemetry(source_rev=newer)
    world.telemetry(source_rev=newer)
    no_fix_cycle(world)
    assert len(webhook.calls) == 1


# --- 8. Damaged records are skipped safely and quarantined --------------------------


@pytest.mark.parametrize(
    ("content", "expected_reason"),
    [
        ("{not-json", "invalid_json"),
        (
            json.dumps(
                {
                    "request_id": "a" * 24,
                    "status": "open",
                    "attempts": "three",
                    "created_at": "2026-01-01T00:00:00Z",
                    "expires_at": "2026-01-02T00:00:00Z",
                    "finding_id": "f",
                    "base_sha": "0" * 40,
                }
            ),
            "invalid_attempts",
        ),
        (
            json.dumps(
                {
                    "request_id": "b" * 24,
                    "status": "open",
                    "attempts": 0,
                    "created_at": "not-a-date",
                    "expires_at": "2026-01-02T00:00:00Z",
                    "finding_id": "f",
                    "base_sha": "0" * 40,
                }
            ),
            "invalid_timestamp",
        ),
    ],
)
def test_damaged_records_do_not_break_summary_and_get_quarantined(
    world: World, content: str, expected_reason: str
) -> None:
    rid = "a" * 24 if expected_reason == "invalid_attempts" else "b" * 24
    if expected_reason == "invalid_json":
        rid = "c" * 24
    req_dir = world.config.state_dir / "requests"
    req_dir.mkdir(parents=True, exist_ok=True)
    bad = req_dir / f"{rid}.json"
    bad.write_text(content)

    # Read-only listing/summary never crashes.
    assert list_requests(world.config.state_dir) == []
    assert requests_summary(world.config.state_dir)["counts"]["open"] == 0

    # Mutating cycle path quarantines with a fixed reason code.
    expire_open_requests(world.config.state_dir, now=world.clock[0])
    assert not bad.exists()
    qdir = req_dir / QUARANTINE_DIR_NAME
    assert stat.S_IMODE(qdir.stat().st_mode) == 0o700
    assert (qdir / f"{rid}.json").exists()
    assert (qdir / f"{rid}.json.reason").read_text().strip() == expected_reason


# --- 9. Trusted settings (no CLI overrides, defaults to $STATE_DIR/source) ----------


def test_submit_result_defaults_to_source_and_forbids_overrides(
    world: World,
    webhook: Webhook,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("DESKAGENT_IMPROVEMENT_REPO_CLONE", raising=False)
    assert trusted_repo_clone(world.config.state_dir) == world.config.state_dir / "source"

    for flag in ("--branch=x", "--repo-clone=/tmp/x", "--remote-name=evil", "--remote-branch=dev"):
        with pytest.raises(SystemExit) as exc:
            run_cli(
                world,
                capsys,
                "submit-result",
                f"--request-id={'a' * 24}",
                f"--repo={world.root}",
                f"--sha={'a' * 40}",
                "--summary=ok",
                flag,
            )
        assert exc.value.code == 2

    rid = open_request(world)
    repo, sha = _local_commit(world, write(FIX, "S = 1\n"))
    # Putting a clone only at $STATE_DIR/repo must NOT be used.
    wrong = world.config.state_dir / "repo"
    git(world.root, "clone", "-q", str(world.remote), str(wrong))
    with world.store() as store:
        res = submit_result(
            world.config.state_dir,
            store,
            request_id=rid,
            repo=repo,
            sha=sha,
            summary="Should fail without source",
        )
    assert (res["ok"], res["error"]) == (False, "repo_clone_missing")

    # Moving it to $STATE_DIR/source works without any env var!
    wrong.rename(world.config.state_dir / "source")
    with world.store() as store:
        res = submit_result(
            world.config.state_dir,
            store,
            request_id=rid,
            repo=repo,
            sha=sha,
            summary="Works from source",
        )
    assert res["ok"] is True, res


# --- 10. Pre-SI-4 legacy snapshots expire instead of losing baseline ----------------


def test_legacy_snapshot_missing_top_level_baseline_expires(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    req_path = world.config.state_dir / "requests" / f"{rid}.json"
    snap = json.loads(req_path.read_text())
    assert snap["format"] == REQUEST_FORMAT_V1
    # Simulate pre-SI-4 snapshot: latency/stage/warm_class only inside "issue".
    snap.pop("format", None)
    snap.pop("p50_ms", None)
    snap.pop("stage", None)
    snap.pop("warm_class", None)
    req_path.write_text(json.dumps(snap))

    repo, sha = _local_commit(world, write(FIX, "L = 1\n"))
    code, out = submit(world, capsys, rid, sha, repo=repo)
    assert (code, out["error"]) == (2, "request_expired"), out
    stored = json.loads(req_path.read_text())
    assert stored["status"] == "expired"
    assert stored["expire_reason"] == "legacy_snapshot_missing_baseline"
    assert rows(world) == []


def test_binary_change_in_allowlisted_file_is_held(world: World) -> None:
    def make_bin(tree: Path) -> None:
        target = tree / FIX
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00\x01\x02\x03")

    ok, reason = gate(world, make_bin)
    assert not ok and reason.startswith("binary_file:"), (ok, reason)


# --- 11. Stranded unowned local branch replacement ------------------------------------


def test_stranded_unowned_local_branch_is_replaced_on_resubmit(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    base = main_sha(world)
    branch = f"improvement/req-{rid}"

    # Simulate a crash after creating the local branch, before enqueue_candidate.
    _, stale_sha = _local_commit(world, write(FIX, "STALE = 1\n"), base=base)
    git(
        world.clone,
        "fetch",
        "-q",
        str(world.root / "local-agent"),
        f"{stale_sha}:refs/heads/{branch}",
    )
    assert rows(world) == []

    repo, good_sha = _local_commit(world, write(FIX, "GOOD = 2\n"), base=base)
    code, out = submit(world, capsys, rid, good_sha, repo=repo)
    assert code == 0 and out["ok"] is True, out
    assert git(world.clone, "rev-parse", f"refs/heads/{branch}") == good_sha
    assert [r["candidate_sha"] for r in rows(world)] == [good_sha]


def test_owned_local_branch_at_different_commit_still_conflicts(
    world: World, webhook: Webhook, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = open_request(world)
    base = main_sha(world)
    branch = f"improvement/req-{rid}"
    repo, sha1 = _local_commit(world, write(FIX, "ONE = 1\n"), base=base)
    git(world.clone, "fetch", "-q", str(repo), f"{sha1}:refs/heads/{branch}")
    with world.store() as store:
        # Use kind='revert' so reconcile_submitted_requests skips it and submit
        # specifically exercises the branch-ownership guard under cycle.lock.
        cid = enqueue_candidate(
            store,
            finding_id=record(world, rid)["finding_id"],
            base_sha=base,
            candidate_sha=sha1,
            branch_name=branch,
            allowed_prefixes=REQUESTED_EDIT_PREFIXES,
            requested_code=False,
            notes="owned-by-row",
        )
        store.conn.execute("UPDATE candidates SET kind = 'revert' WHERE id = ?", (cid,))

    repo2, sha2 = _local_commit(world, write(FIX, "TWO = 2\n"), base=base)
    code, out = submit(world, capsys, rid, sha2, repo=repo2)
    assert (code, out["error"]) == (2, "local_branch_conflict"), out
    assert git(world.clone, "rev-parse", f"refs/heads/{branch}") == sha1


# --- 12. Non-UTF-8 and oversized request records ------------------------------------


def test_non_utf8_and_oversized_request_files_are_skipped_and_quarantined(world: World) -> None:
    req_dir = world.config.state_dir / "requests"
    req_dir.mkdir(parents=True, exist_ok=True)
    rid_bad = "d" * 24
    bad_utf8 = req_dir / f"{rid_bad}.json"
    bad_utf8.write_bytes(b"\xff\xfe\x80\x81")

    # Read-only listing/summary never raises on non-UTF-8 bytes.
    assert list_requests(world.config.state_dir) == []
    assert requests_summary(world.config.state_dir)["counts"]["open"] == 0

    # Mutating expiry quarantines with invalid_encoding.
    expire_open_requests(world.config.state_dir, now=world.clock[0])
    qdir = req_dir / QUARANTINE_DIR_NAME
    assert not bad_utf8.exists()
    assert (qdir / f"{rid_bad}.json.reason").read_text().strip() == "invalid_encoding"

    # Orphan scan in loop.py uses the same bounded reader and quarantines invalid UTF-8.
    rid_orphan = "e" * 24
    bad_orphan = req_dir / f"{rid_orphan}.json"
    bad_orphan.write_bytes(b"\x80\x81\x82")
    with world.store() as store:
        owned_branches, owned_ids = loop._owned_branch_and_short_ids(
            store, state_dir=world.config.state_dir
        )
    assert owned_branches == set()
    assert owned_ids == set()
    assert not bad_orphan.exists()
    assert (qdir / f"{rid_orphan}.json.reason").read_text().strip() == "invalid_encoding"

    # Oversized file is quarantined as oversized without crashing.
    rid_big = "f" * 24
    big_file = req_dir / f"{rid_big}.json"
    big_file.write_bytes(b" " * (MAX_REQUEST_FILE_BYTES + 10))
    assert read_request_file(big_file, quarantine=True) is None
    assert not big_file.exists()
    assert (qdir / f"{rid_big}.json.reason").read_text().strip() == "oversized"


# --- 13. Unmerged ci_failed / held retry compares against base or requested build ---


@pytest.mark.parametrize("state", ["ci_failed", "held"])
def test_unmerged_ci_failed_or_held_retries_on_build_descending_from_base_or_request(
    world: World, webhook: Webhook, state: str
) -> None:
    req_rev = push_main(world, "req.txt", "req\n")
    base_rev = push_main(world, "base.txt", "base\n")
    git(world.clone, "fetch", "-q", "origin")

    # Create a real UNMERGED candidate commit on a side branch (never on main).
    _, cand_sha = _local_commit(world, write(FIX, f"FAIL_{state} = 1\n"), base=base_rev)
    git(world.clone, "fetch", "-q", str(world.root / "local-agent"), f"{cand_sha}:refs/cu2-test/u")
    newer_main = push_main(world, "newer.txt", "newer\n")
    git(world.clone, "fetch", "-q", "origin")

    # Open request snapshot at req_rev.
    rid = open_request(world, source_rev=req_rev)
    finding_id = record(world, rid)["finding_id"]
    req_path = world.config.state_dir / "requests" / f"{rid}.json"
    snap = json.loads(req_path.read_text())
    snap["status"] = "submitted"
    snap["source_rev"] = req_rev
    snap["base_sha"] = base_rev
    req_path.write_text(json.dumps(snap))

    with world.store() as store:
        cid = enqueue_candidate(
            store,
            finding_id=finding_id,
            base_sha=base_rev,
            candidate_sha=cand_sha,
            branch_name=f"improvement/req-{rid}",
            allowed_prefixes=REQUESTED_EDIT_PREFIXES,
            requested_code=True,
            notes=f"req-{rid}",
        )
        store.conn.execute("UPDATE candidates SET state = ? WHERE id = ?", (state, cid))

    webhook.calls.clear()
    # Same requested build and same base_sha stay blocked.
    world.telemetry(source_rev=req_rev)
    no_fix_cycle(world)
    assert webhook.calls == []

    world.telemetry(source_rev=base_rev)
    no_fix_cycle(world)
    assert webhook.calls == []

    # A build descending from base_sha/req_rev (NOT from unmerged cand_sha) triggers a retry!
    world.telemetry(source_rev=newer_main)
    world.telemetry(source_rev=newer_main)
    res = no_fix_cycle(world)
    assert "improvement_request_sent" in res.notes, res.notes
    assert len(webhook.calls) == 1
