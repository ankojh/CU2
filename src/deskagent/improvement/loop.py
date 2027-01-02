"""Single-locked improvement cycle, restricted proposals and isolated git worktrees.

Guarantees (CU2 improvement ticket sections 2-4):
- Single exclusive non-blocking advisory lock (``cycle.lock``); contention skips
  cleanly without modifying database or repositories.
- Persistent disable switch (``control_flags.disabled`` or ``DISABLED`` file).
- Fetches ``origin/main`` non-interactively in a **dedicated clone** only;
  never resets or edits a working checkout.  If fetch fails, ingestion and
  digest continue while edits are deferred.
- Restricted proposal interface (typed ``ProposalInput`` / ``ProposalOutput``)
  with strict path allowlist/denylist, max files/diff budget and NO shell
  execution of model output.
- Fresh ``git worktree`` per candidate, fixed test command with timeout,
  matched before/after benchmark comparison, cleanup on exit.
- Passing commits remain on local branches for review.  No unattended merge
  to ``main``, push or app replacement.
- Post-release regression detection distinguishes ``branch_test`` from
  ``deployed`` evidence and can disable regressing reuse features with a
  documented rollback command.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .analyzer import (
    DEFAULT_MIN_SAMPLE_COUNT,
    RankedIssue,
    compute_percentile,
    detect_recurring_patterns,
    rank_issues,
    recompute_affected_runs,
)
from .digest import write_digest_artifacts
from .research import fetch_arxiv_research, lookup_research, seed_baseline_research
from .schema import (
    DEFAULT_AGGREGATE_RETENTION_DAYS,
    DEFAULT_EVENT_RETENTION_DAYS,
    FILE_MODE,
    ensure_private_dir,
    utc_now_iso,
)
from .store import ImprovementStore

__all__ = [
    "ALLOWED_EDIT_PREFIXES",
    "DEFAULT_COOLDOWN_HOURS",
    "DEFAULT_MAX_CANDIDATES_PER_DAY",
    "DEFAULT_MAX_DIFF_LINES",
    "DEFAULT_MAX_FILES",
    "PROHIBITED_PATH_SUBSTRINGS",
    "BenchmarkResult",
    "CycleConfig",
    "CycleResult",
    "ProposalEdit",
    "ProposalInput",
    "ProposalOutput",
    "ProposalValidationError",
    "check_candidate_paths",
    "deterministic_profile_cache_proposal",
    "evaluate_released_candidates",
    "mark_candidate_released",
    "rollback_candidate",
    "run_cycle",
    "validate_proposal",
]

DEFAULT_MAX_CANDIDATES_PER_DAY = 1
DEFAULT_COOLDOWN_HOURS = 24
DEFAULT_MAX_FILES = 3
DEFAULT_MAX_DIFF_LINES = 120
DEFAULT_TEST_TIMEOUT_S = 120.0
DEFAULT_REGRESSION_PCT = 10.0

# Strict edit allowlist for unattended candidate proposals.
ALLOWED_EDIT_PREFIXES: tuple[str, ...] = (
    "src/deskagent/learning/",
    "src/deskagent/improvement/cache.py",
    "src/deskagent/improvement/cache_config.json",
    "mac/DeskAgent/SceneReader.swift",
)

# Prohibited paths/substrings: approval, Stop, isolation, credentials, scheduler,
# verification gates, test gates and loop safety guards can NEVER be edited.
PROHIBITED_PATH_SUBSTRINGS: tuple[str, ...] = (
    "actiongate",
    "approval",
    "stop",
    "ownertakeover",
    "backgroundwindowgate",
    "fastpathauth",
    "fastpathverify",
    "keystore",
    "credential",
    "secret",
    "safety/",
    "permit.py",
    "policy.py",
    "scope.py",
    "redact.py",
    "tests/",
    "packaging/",
    "systemd",
    "launchd",
    ".github/",
    "receiver.py",
    "sender.py",
    "loop.py",
    "schema.py",
    "store.py",
    "promote.py",
    "rollback.py",
    "authorized_keys",
)

_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,180}$")


class ProposalValidationError(ValueError):
    """Raised when a candidate proposal violates path, diff or format guards."""


@dataclass(frozen=True)
class ProposalInput:
    """Fixed sanitized input handed to a proposal generator (no raw logs)."""

    finding_id: str
    stage: str
    flow: str
    base_sha: str
    metric_name: str
    baseline_p50_ms: float
    sample_count: int
    allowed_prefixes: tuple[str, ...]
    max_files: int
    max_diff_lines: int
    code_location: str


@dataclass(frozen=True)
class ProposalEdit:
    path: str
    old: str
    new: str


@dataclass(frozen=True)
class ProposalOutput:
    """Restricted typed output: exact substring replacements only, no shell."""

    finding_id: str
    summary: str
    rationale: str
    feature_flag: str
    edits: tuple[ProposalEdit, ...]


@dataclass(frozen=True)
class BenchmarkResult:
    metric_name: str
    value: float
    sample_count: int
    ok: bool


@dataclass(frozen=True)
class CycleConfig:
    state_dir: Path
    inbox_dir: Path
    digest_dir: Path
    db_path: Path | None = None
    repo_clone: Path | None = None
    worktrees_dir: Path | None = None
    min_samples: int = DEFAULT_MIN_SAMPLE_COUNT
    max_candidates_per_day: int = DEFAULT_MAX_CANDIDATES_PER_DAY
    cooldown_hours: int = DEFAULT_COOLDOWN_HOURS
    max_files: int = DEFAULT_MAX_FILES
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES
    test_command: tuple[str, ...] | None = None
    test_timeout_s: float = DEFAULT_TEST_TIMEOUT_S
    event_retention_days: int = DEFAULT_EVENT_RETENTION_DAYS
    aggregate_retention_days: int = DEFAULT_AGGREGATE_RETENTION_DAYS
    baseline_rev: str | None = None
    prune_inbox: bool = True
    enable_edits: bool = True
    fetch_remote: bool = True
    remote_name: str = "origin"
    remote_branch: str = "main"
    regression_pct: float = DEFAULT_REGRESSION_PCT
    enable_public_research: bool = True


@dataclass(frozen=True)
class CycleResult:
    status: str
    locked_out: bool
    disabled: bool
    batches_processed: int
    events_inserted: int
    runs_updated: int
    issues_count: int
    patterns_count: int
    regressed_candidates: int
    digest_path: str | None
    evidence_path: str | None
    base_sha: str | None
    fetch_status: str
    candidate_status: str
    candidate_branch: str | None
    candidate_sha: str | None
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "locked_out": self.locked_out,
            "disabled": self.disabled,
            "batches_processed": self.batches_processed,
            "events_inserted": self.events_inserted,
            "runs_updated": self.runs_updated,
            "issues_count": self.issues_count,
            "patterns_count": self.patterns_count,
            "regressed_candidates": self.regressed_candidates,
            "digest_path": self.digest_path,
            "evidence_path": self.evidence_path,
            "base_sha": self.base_sha,
            "fetch_status": self.fetch_status,
            "candidate_status": self.candidate_status,
            "candidate_branch": self.candidate_branch,
            "candidate_sha": self.candidate_sha,
            "notes": list(self.notes),
        }


ProposalProvider = Callable[[ProposalInput, Path], ProposalOutput | None]
BenchmarkRunner = Callable[[Path, RankedIssue], BenchmarkResult]


@contextlib.contextmanager
def _cycle_lock(lock_path: Path) -> Iterator[bool]:
    ensure_private_dir(lock_path.parent)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), FILE_MODE)
    acquired = False
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def check_candidate_paths(
    rel_path: str,
    *,
    allowed_prefixes: Sequence[str] = ALLOWED_EDIT_PREFIXES,
) -> str:
    """Validate that *rel_path* is safe, allowlisted and not prohibited."""
    if not isinstance(rel_path, str) or _SAFE_REL_PATH_RE.fullmatch(rel_path) is None:
        raise ProposalValidationError(f"unsafe candidate path: {rel_path!r}")
    if rel_path.startswith("/") or ".." in rel_path.split("/") or rel_path.startswith("."):
        raise ProposalValidationError(f"path traversal or hidden path refused: {rel_path}")
    lowered = rel_path.lower()
    for banned in PROHIBITED_PATH_SUBSTRINGS:
        if banned in lowered:
            raise ProposalValidationError(f"prohibited path blocked ({banned}): {rel_path}")
    if not any(rel_path == prefix or rel_path.startswith(prefix) for prefix in allowed_prefixes):
        raise ProposalValidationError(f"path outside edit allowlist: {rel_path}")
    return rel_path


def validate_proposal(
    proposal: ProposalOutput,
    *,
    allowed_prefixes: Sequence[str] = ALLOWED_EDIT_PREFIXES,
    max_files: int = DEFAULT_MAX_FILES,
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES,
) -> list[str]:
    """Validate a restricted proposal against path allowlist, denylist and diff limits."""
    if not proposal.edits:
        raise ProposalValidationError("proposal contains no edits")
    if not proposal.summary.strip():
        raise ProposalValidationError("proposal summary is empty")
    touched_files: list[str] = []
    changed_lines = 0
    for edit in proposal.edits:
        safe = check_candidate_paths(edit.path, allowed_prefixes=allowed_prefixes)
        if safe not in touched_files:
            touched_files.append(safe)
        if not edit.old:
            raise ProposalValidationError("edit 'old' text must be non-empty")
        if edit.old == edit.new:
            raise ProposalValidationError("edit is a no-op")
        changed_lines += max(len(edit.old.splitlines()), len(edit.new.splitlines()))
    if len(touched_files) > max_files:
        raise ProposalValidationError(
            f"proposal touches {len(touched_files)} files (max {max_files})"
        )
    if changed_lines > max_diff_lines:
        raise ProposalValidationError(
            f"proposal changes {changed_lines} lines (max {max_diff_lines})"
        )
    return touched_files


def _apply_edits(worktree: Path, edits: Sequence[ProposalEdit]) -> None:
    root = worktree.resolve()
    for edit in edits:
        target = (root / edit.path).resolve()
        if root not in target.parents:
            raise ProposalValidationError(f"edit escapes worktree: {edit.path}")
        if not target.is_file():
            raise ProposalValidationError(f"target file does not exist: {edit.path}")
        content = target.read_text(encoding="utf-8")
        count = content.count(edit.old)
        if count != 1:
            raise ProposalValidationError(
                f"edit 'old' block must match exactly once in {edit.path} (found {count})"
            )
        updated = content.replace(edit.old, edit.new, 1)
        target.write_text(updated, encoding="utf-8")


def deterministic_profile_cache_proposal(
    proposal_input: ProposalInput,
    repo_root: Path,
) -> ProposalOutput | None:
    """Deterministic bounded offline optimization for ``cache_config.json`` or profile cache."""
    if proposal_input.stage not in ("profile_lookup", "scene_cache", "scene_ready"):
        return None
    config_rel = "src/deskagent/improvement/cache_config.json"
    config_path = repo_root / config_rel
    if not config_path.is_file():
        return None
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if (
        raw.get("profile_cache_enabled") is True
        and int(raw.get("profile_cache_max_entries", 0)) >= 64
    ):
        return None
    updated = dict(raw)
    updated["profile_cache_enabled"] = True
    updated["profile_cache_max_entries"] = max(64, int(raw.get("profile_cache_max_entries", 16)))
    updated["profile_cache_ttl_s"] = max(30, int(raw.get("profile_cache_ttl_s", 5)))
    old_text = config_path.read_text(encoding="utf-8")
    new_text = json.dumps(updated, indent=2, sort_keys=True) + "\n"
    if old_text == new_text:
        return None
    return ProposalOutput(
        finding_id=proposal_input.finding_id,
        summary="Enable bounded read-only profile cache with safe TTL and capacity",
        rationale="Repeated read-only lookups exceeded stage budget; enable bounded semantic cache with revision drift invalidation.",
        feature_flag="profile_cache",
        edits=(ProposalEdit(path=config_rel, old=old_text, new=new_text),),
    )


def _git(repo: Path, *args: str, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def _fetch_dedicated_clone(
    repo_clone: Path,
    *,
    remote_name: str,
    remote_branch: str,
) -> tuple[bool, str | None, str]:
    if not (repo_clone / ".git").exists():
        return False, None, "clone_missing"
    fetch = _git(repo_clone, "fetch", "--no-tags", "--quiet", remote_name, remote_branch)
    if fetch.returncode != 0:
        return False, None, "fetch_failed"
    rev = _git(repo_clone, "rev-parse", f"{remote_name}/{remote_branch}")
    if rev.returncode != 0 or not rev.stdout.strip():
        return False, None, "rev_parse_failed"
    return True, rev.stdout.strip(), "ok"


def _candidates_created_today(store: ImprovementStore, ref_utc: datetime) -> int:
    day_prefix = ref_utc.strftime("%Y-%m-%d")
    row = store.conn.execute(
        "SELECT COUNT(*) AS n FROM candidates WHERE created_at LIKE ?",
        (f"{day_prefix}%",),
    ).fetchone()
    return int(row["n"]) if row else 0


def _is_deduped_or_cooling(
    store: ImprovementStore,
    *,
    dedupe_key: str,
    finding_id: str,
    ref_utc: datetime,
) -> bool:
    row = store.conn.execute(
        "SELECT state FROM candidates WHERE dedupe_key = ?", (dedupe_key,)
    ).fetchone()
    if row is not None:
        return True
    ref_iso = ref_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    cool = store.conn.execute(
        """
        SELECT cooldown_until FROM candidates
        WHERE finding_id = ? AND cooldown_until IS NOT NULL AND cooldown_until > ?
        LIMIT 1
        """,
        (finding_id, ref_iso),
    ).fetchone()
    return cool is not None


def _record_candidate(
    store: ImprovementStore,
    *,
    dedupe_key: str,
    finding_id: str,
    state: str,
    base_sha: str,
    candidate_sha: str | None = None,
    branch_name: str | None = None,
    metric_name: str | None = None,
    baseline_value: float | None = None,
    candidate_value: float | None = None,
    delta_pct: float | None = None,
    sample_count: int = 0,
    changed_files: Sequence[str] = (),
    revert_cmd: str | None = None,
    evidence_kind: str = "branch_test",
    cooldown_until: str | None = None,
    notes: str | None = None,
) -> None:
    now_iso = utc_now_iso()
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO candidates(
                dedupe_key, finding_id, state, base_sha, candidate_sha, branch_name,
                metric_name, baseline_value, candidate_value, delta_pct, sample_count,
                changed_files_json, revert_cmd, evidence_kind, cooldown_until, notes,
                created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                dedupe_key,
                finding_id,
                state,
                base_sha,
                candidate_sha,
                branch_name,
                metric_name,
                baseline_value,
                candidate_value,
                delta_pct,
                sample_count,
                json.dumps(list(changed_files), separators=(",", ":")),
                revert_cmd,
                evidence_kind,
                cooldown_until,
                notes,
                now_iso,
                now_iso,
            ),
        )


def _run_candidate_attempt(
    store: ImprovementStore,
    issue: RankedIssue,
    *,
    config: CycleConfig,
    base_sha: str,
    ref_utc: datetime,
    proposal_provider: ProposalProvider,
    benchmark_runner: BenchmarkRunner | None,
) -> tuple[str, str | None, str | None]:
    dedupe_key = hashlib.sha256(f"{issue.finding_id}|{base_sha}".encode()).hexdigest()[:24]
    if _is_deduped_or_cooling(
        store, dedupe_key=dedupe_key, finding_id=issue.finding_id, ref_utc=ref_utc
    ):
        return "deduped_or_cooling", None, None

    if _candidates_created_today(store, ref_utc) >= config.max_candidates_per_day:
        return "daily_cap_reached", None, None

    assert config.repo_clone is not None
    short_id = dedupe_key[:8]
    branch_name = f"improvement/{ref_utc.strftime('%Y%m%d')}-{short_id}"
    wt_root = ensure_private_dir(config.worktrees_dir or (config.state_dir / "worktrees"))
    worktree = wt_root / f"wt-{short_id}"
    if worktree.exists():
        _git(config.repo_clone, "worktree", "remove", "--force", str(worktree))
        shutil.rmtree(worktree, ignore_errors=True)

    add_wt = _git(config.repo_clone, "worktree", "add", "-B", branch_name, str(worktree), base_sha)
    if add_wt.returncode != 0:
        return "worktree_failed", None, None

    cooldown_iso = (ref_utc + timedelta(hours=config.cooldown_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    keep_branch = False
    try:
        proposal_in = ProposalInput(
            finding_id=issue.finding_id,
            stage=issue.stage,
            flow=issue.flow,
            base_sha=base_sha,
            metric_name=f"{issue.stage}.p50_ms",
            baseline_p50_ms=issue.p50_ms,
            sample_count=issue.count,
            allowed_prefixes=ALLOWED_EDIT_PREFIXES,
            max_files=config.max_files,
            max_diff_lines=config.max_diff_lines,
            code_location=issue.code_location,
        )
        proposal = proposal_provider(proposal_in, worktree)
        if proposal is None:
            return "no_proposal", None, None

        try:
            changed_files = validate_proposal(
                proposal,
                allowed_prefixes=ALLOWED_EDIT_PREFIXES,
                max_files=config.max_files,
                max_diff_lines=config.max_diff_lines,
            )
        except ProposalValidationError as exc:
            _record_candidate(
                store,
                dedupe_key=dedupe_key,
                finding_id=issue.finding_id,
                state="rejected",
                base_sha=base_sha,
                cooldown_until=cooldown_iso,
                notes=f"proposal_rejected:{exc}"[:240],
            )
            return "rejected_guardrail", None, None

        baseline_bench: BenchmarkResult | None = None
        if benchmark_runner is not None:
            baseline_bench = benchmark_runner(worktree, issue)
            if not baseline_bench.ok:
                _record_candidate(
                    store,
                    dedupe_key=dedupe_key,
                    finding_id=issue.finding_id,
                    state="rejected",
                    base_sha=base_sha,
                    cooldown_until=cooldown_iso,
                    notes="baseline_reproduction_failed",
                )
                return "rejected_baseline_failed", None, None

        if not config.test_command and benchmark_runner is None:
            _record_candidate(
                store,
                dedupe_key=dedupe_key,
                finding_id=issue.finding_id,
                state="skipped",
                base_sha=base_sha,
                cooldown_until=cooldown_iso,
                notes="no_verification_gate",
            )
            return "skipped_no_verification_gate", None, None

        try:
            _apply_edits(worktree, proposal.edits)
        except ProposalValidationError as exc:
            _record_candidate(
                store,
                dedupe_key=dedupe_key,
                finding_id=issue.finding_id,
                state="rejected",
                base_sha=base_sha,
                cooldown_until=cooldown_iso,
                notes=f"apply_failed:{exc}"[:240],
            )
            return "rejected_apply_failed", None, None

        if config.test_command:
            try:
                test_proc = subprocess.run(
                    list(config.test_command),
                    cwd=worktree,
                    capture_output=True,
                    text=True,
                    timeout=config.test_timeout_s,
                    check=False,
                )
                if test_proc.returncode != 0:
                    _record_candidate(
                        store,
                        dedupe_key=dedupe_key,
                        finding_id=issue.finding_id,
                        state="rejected",
                        base_sha=base_sha,
                        changed_files=changed_files,
                        cooldown_until=cooldown_iso,
                        notes=f"tests_failed_exit_{test_proc.returncode}",
                    )
                    return "rejected_tests_failed", None, None
            except subprocess.TimeoutExpired:
                _record_candidate(
                    store,
                    dedupe_key=dedupe_key,
                    finding_id=issue.finding_id,
                    state="rejected",
                    base_sha=base_sha,
                    changed_files=changed_files,
                    cooldown_until=cooldown_iso,
                    notes="tests_timeout",
                )
                return "rejected_tests_timeout", None, None

        delta_pct: float | None = None
        base_val: float | None = issue.p50_ms
        cand_val: float | None = None
        metric_name = f"{issue.stage}.p50_ms"
        sample_count = issue.count
        if benchmark_runner is not None and baseline_bench is not None:
            cand_bench = benchmark_runner(worktree, issue)
            metric_name = cand_bench.metric_name
            base_val = baseline_bench.value
            cand_val = cand_bench.value
            sample_count = cand_bench.sample_count
            if not cand_bench.ok or cand_bench.value >= baseline_bench.value:
                delta_pct = (
                    round(
                        ((cand_bench.value - baseline_bench.value) / baseline_bench.value) * 100.0,
                        2,
                    )
                    if baseline_bench.value > 0
                    else 0.0
                )
                _record_candidate(
                    store,
                    dedupe_key=dedupe_key,
                    finding_id=issue.finding_id,
                    state="rejected",
                    base_sha=base_sha,
                    metric_name=metric_name,
                    baseline_value=base_val,
                    candidate_value=cand_val,
                    delta_pct=delta_pct,
                    sample_count=sample_count,
                    changed_files=changed_files,
                    cooldown_until=cooldown_iso,
                    notes="no_improvement_or_regression",
                )
                return "rejected_regression", None, None
            delta_pct = (
                round(((cand_bench.value - baseline_bench.value) / baseline_bench.value) * 100.0, 2)
                if baseline_bench.value > 0
                else 0.0
            )

        # Commit passing candidate strictly on the isolated local branch.
        _git(worktree, "add", "--", *changed_files)
        env = dict(os.environ)
        env.setdefault("GIT_AUTHOR_NAME", "CU2 Improvement Loop")
        env.setdefault("GIT_AUTHOR_EMAIL", "improvement@local.invalid")
        env.setdefault("GIT_COMMITTER_NAME", "CU2 Improvement Loop")
        env.setdefault("GIT_COMMITTER_EMAIL", "improvement@local.invalid")
        commit_proc = subprocess.run(
            ["git", "-C", str(worktree), "commit", "-m", f"improvement: {proposal.summary}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30.0,
            check=False,
        )
        if commit_proc.returncode != 0:
            _record_candidate(
                store,
                dedupe_key=dedupe_key,
                finding_id=issue.finding_id,
                state="rejected",
                base_sha=base_sha,
                changed_files=changed_files,
                cooldown_until=cooldown_iso,
                notes="commit_failed",
            )
            return "rejected_commit_failed", None, None

        head = _git(worktree, "rev-parse", "HEAD")
        cand_sha = head.stdout.strip()
        revert_cmd = f"git branch -D {branch_name}  # or after merge: git revert {cand_sha}"
        _record_candidate(
            store,
            dedupe_key=dedupe_key,
            finding_id=issue.finding_id,
            state="tested",
            base_sha=base_sha,
            candidate_sha=cand_sha,
            branch_name=branch_name,
            metric_name=metric_name,
            baseline_value=base_val,
            candidate_value=cand_val,
            delta_pct=delta_pct,
            sample_count=sample_count,
            changed_files=changed_files,
            revert_cmd=revert_cmd,
            evidence_kind="branch_test",
            notes=proposal.feature_flag,
        )
        keep_branch = True
        return "tested", branch_name, cand_sha
    finally:
        _git(config.repo_clone, "worktree", "remove", "--force", str(worktree))
        if worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)
        if not keep_branch:
            _git(config.repo_clone, "branch", "-D", branch_name)


def mark_candidate_released(
    store: ImprovementStore,
    *,
    candidate_id: int,
    release_rev: str,
    released_at: str | None = None,
) -> bool:
    """Promote a ``tested`` candidate to ``released`` so future cycles compare deployed data."""
    now_iso = released_at or utc_now_iso()
    with store.transaction() as conn:
        cur = conn.execute(
            """
            UPDATE candidates
            SET state = 'released', evidence_kind = 'deployed',
                release_rev = ?, released_at = ?, updated_at = ?
            WHERE id = ? AND state = 'tested'
            """,
            (release_rev, now_iso, now_iso, candidate_id),
        )
        return (cur.rowcount or 0) > 0


def _write_disabled_features_file(store: ImprovementStore, features: Sequence[str]) -> None:
    """Persist disabled reuse flags to disabled_features.json beside the store DB."""
    from .schema import atomic_write_private

    target = store.db_path.parent / "disabled_features.json"
    payload = (json.dumps(sorted(set(features)), indent=2) + "\n").encode("utf-8")
    atomic_write_private(target, payload)


def rollback_candidate(
    store: ImprovementStore,
    *,
    candidate_id: int,
    feature_flag: str | None = None,
    reason: str = "operator_rollback",
) -> dict[str, Any]:
    """Mark candidate rolled back and disable any associated reuse feature flag."""
    row = store.conn.execute("SELECT * FROM candidates WHERE id = ?", (candidate_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": "candidate_not_found"}
    flag = feature_flag or (str(row["notes"]) if row["notes"] else None)
    disabled_features: list[str] = list(store.get_flag("disabled_features", []))
    if flag and flag not in disabled_features and "/" not in flag and ":" not in flag:
        disabled_features.append(flag)
        sorted_flags = sorted(disabled_features)
        store.set_flag("disabled_features", sorted_flags)
        _write_disabled_features_file(store, sorted_flags)
    with store.transaction() as conn:
        conn.execute(
            "UPDATE candidates SET state = 'rolled_back', updated_at = ?, notes = ? WHERE id = ?",
            (utc_now_iso(), reason[:200], candidate_id),
        )
    return {
        "ok": True,
        "candidate_id": candidate_id,
        "state": "rolled_back",
        "disabled_features": sorted(disabled_features),
        "revert_cmd": row["revert_cmd"],
    }


def evaluate_released_candidates(
    store: ImprovementStore,
    *,
    min_samples: int = DEFAULT_MIN_SAMPLE_COUNT,
    regression_pct: float = DEFAULT_REGRESSION_PCT,
) -> int:
    """Compare matched deployed observations strictly AFTER release_rev is identified."""
    released = store.conn.execute(
        "SELECT * FROM candidates WHERE state = 'released' AND release_rev IS NOT NULL"
    ).fetchall()
    regressed_count = 0
    for cand in released:
        release_rev = str(cand["release_rev"])
        baseline_val = cand["baseline_value"]
        metric_name = str(cand["metric_name"] or "")
        if baseline_val is None or float(baseline_val) <= 0:
            continue
        stage = metric_name.split(".", 1)[0] if "." in metric_name else metric_name
        finding_id = str(cand["finding_id"] or "")
        all_stage_rows = store.conn.execute(
            "SELECT host, flow, warm_class, samples_json FROM time_buckets WHERE source_rev = ? AND stage = ?",
            (release_rev, stage),
        ).fetchall()
        matched_rows = [
            r
            for r in all_stage_rows
            if hashlib.sha256(f"{stage}|{r['flow']}|{r['warm_class']}".encode()).hexdigest()[:12]
            == finding_id.removeprefix("fnd_")
        ]
        rows = matched_rows if matched_rows else all_stage_rows
        samples: list[float] = []
        for r in rows:
            samples.extend(float(x) for x in json.loads(str(r["samples_json"])))
        if len(samples) < min_samples:
            continue
        observed_p50 = compute_percentile(samples, 50.0)
        threshold = float(baseline_val) * (1.0 + regression_pct / 100.0)
        delta_pct = round(((observed_p50 - float(baseline_val)) / float(baseline_val)) * 100.0, 2)
        if observed_p50 > threshold:
            feature = str(cand["notes"] or "")
            disabled_features: list[str] = list(store.get_flag("disabled_features", []))
            if (
                feature
                and feature not in disabled_features
                and "/" not in feature
                and ":" not in feature
            ):
                disabled_features.append(feature)
                sorted_flags = sorted(disabled_features)
                store.set_flag("disabled_features", sorted_flags)
                _write_disabled_features_file(store, sorted_flags)
            with store.transaction() as conn:
                conn.execute(
                    """
                    UPDATE candidates
                    SET state = 'regressed', candidate_value = ?, delta_pct = ?,
                        sample_count = ?, updated_at = ?,
                        revert_cmd = COALESCE(revert_cmd, ?)
                    WHERE id = ?
                    """,
                    (
                        observed_p50,
                        delta_pct,
                        len(samples),
                        utc_now_iso(),
                        f"git revert {release_rev}",
                        int(cand["id"]),
                    ),
                )
            regressed_count += 1
        else:
            with store.transaction() as conn:
                conn.execute(
                    """
                    UPDATE candidates
                    SET candidate_value = ?, delta_pct = ?, sample_count = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (observed_p50, delta_pct, len(samples), utc_now_iso(), int(cand["id"])),
                )
    return regressed_count


def run_cycle(
    config: CycleConfig,
    *,
    proposal_provider: ProposalProvider | None = None,
    benchmark_runner: BenchmarkRunner | None = None,
    research_fetcher: Callable[[str], list[dict[str, str]]] | None = None,
    now_utc: datetime | None = None,
) -> CycleResult:
    """Execute one locked improvement cycle on the mini."""
    ref_utc = now_utc or datetime.now(UTC)
    ensure_private_dir(config.state_dir)
    ensure_private_dir(config.digest_dir)
    db_path = config.db_path or (config.state_dir / "improvement.sqlite3")
    lock_path = config.state_dir / "cycle.lock"

    with _cycle_lock(lock_path) as acquired:
        if not acquired:
            return CycleResult(
                status="locked",
                locked_out=True,
                disabled=False,
                batches_processed=0,
                events_inserted=0,
                runs_updated=0,
                issues_count=0,
                patterns_count=0,
                regressed_candidates=0,
                digest_path=None,
                evidence_path=None,
                base_sha=None,
                fetch_status="skipped_locked",
                candidate_status="skipped_locked",
                candidate_branch=None,
                candidate_sha=None,
                notes=("Another improvement cycle holds cycle.lock.",),
            )

        with ImprovementStore(db_path) as store:
            if store.is_disabled():
                return CycleResult(
                    status="disabled",
                    locked_out=False,
                    disabled=True,
                    batches_processed=0,
                    events_inserted=0,
                    runs_updated=0,
                    issues_count=0,
                    patterns_count=0,
                    regressed_candidates=0,
                    digest_path=None,
                    evidence_path=None,
                    base_sha=None,
                    fetch_status="skipped_disabled",
                    candidate_status="skipped_disabled",
                    candidate_branch=None,
                    candidate_sha=None,
                    notes=("Improvement loop is persistently disabled.",),
                )

            seed_baseline_research(store)
            ingest = store.ingest_inbox(
                config.inbox_dir,
                prune_processed=config.prune_inbox,
                received_at=ref_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
            to_recompute = store.get_pending_recompute() | set(ingest.affected_runs)
            runs_updated = recompute_affected_runs(store, to_recompute)
            store.clear_pending_recompute(to_recompute)
            store.prune_retention(
                event_retention_days=config.event_retention_days,
                aggregate_retention_days=config.aggregate_retention_days,
                now_utc=ref_utc,
            )
            patterns = detect_recurring_patterns(store)
            regressed = evaluate_released_candidates(
                store,
                min_samples=config.min_samples,
                regression_pct=config.regression_pct,
            )
            issues = rank_issues(
                store,
                limit=5,
                min_samples=config.min_samples,
                baseline_rev=config.baseline_rev,
            )
            if issues and (research_fetcher is not None or config.enable_public_research):
                top = issues[0]
                active_fetcher = (
                    research_fetcher if research_fetcher is not None else fetch_arxiv_research
                )
                lookup_research(
                    store,
                    f"computer use {top.stage} {top.flow} latency",
                    fetcher=active_fetcher,
                    now_utc=ref_utc,
                )
            md_path, json_path = write_digest_artifacts(
                store,
                config.digest_dir,
                issues=issues,
                baseline_rev=config.baseline_rev,
            )
            store.set_flag("last_cycle_at", ref_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))

            base_sha: str | None = None
            fetch_status = "disabled"
            candidate_status = "idle"
            candidate_branch: str | None = None
            candidate_sha: str | None = None
            notes: list[str] = []

            if config.enable_edits and config.repo_clone is not None:
                if config.fetch_remote:
                    ok_fetch, sha, f_status = _fetch_dedicated_clone(
                        config.repo_clone,
                        remote_name=config.remote_name,
                        remote_branch=config.remote_branch,
                    )
                    fetch_status = f_status
                    base_sha = sha
                    if not ok_fetch:
                        candidate_status = "deferred_fetch_failed"
                        notes.append(
                            "Git fetch failed; ingestion and digest completed, edits deferred."
                        )
                else:
                    rev = _git(config.repo_clone, "rev-parse", "HEAD")
                    if rev.returncode == 0 and rev.stdout.strip():
                        base_sha = rev.stdout.strip()
                        fetch_status = "local_head"
                    else:
                        fetch_status = "rev_parse_failed"
                        candidate_status = "deferred_no_base"

                if base_sha is not None and issues:
                    provider = proposal_provider or deterministic_profile_cache_proposal
                    candidate_status, candidate_branch, candidate_sha = _run_candidate_attempt(
                        store,
                        issues[0],
                        config=config,
                        base_sha=base_sha,
                        ref_utc=ref_utc,
                        proposal_provider=provider,
                        benchmark_runner=benchmark_runner,
                    )
                    # Refresh digest to show latest candidate attempt.
                    issues = rank_issues(
                        store,
                        limit=5,
                        min_samples=config.min_samples,
                        baseline_rev=config.baseline_rev,
                    )
                    md_path, json_path = write_digest_artifacts(
                        store,
                        config.digest_dir,
                        issues=issues,
                        baseline_rev=config.baseline_rev,
                    )
                elif base_sha is not None and not issues:
                    candidate_status = "idle_no_issues"

            return CycleResult(
                status="ok",
                locked_out=False,
                disabled=False,
                batches_processed=ingest.batches_processed,
                events_inserted=ingest.events_inserted,
                runs_updated=runs_updated,
                issues_count=len(issues),
                patterns_count=len(patterns),
                regressed_candidates=regressed,
                digest_path=str(md_path),
                evidence_path=str(json_path),
                base_sha=base_sha,
                fetch_status=fetch_status,
                candidate_status=candidate_status,
                candidate_branch=candidate_branch,
                candidate_sha=candidate_sha,
                notes=tuple(notes),
            )
