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
import math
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
from .handoff import expire_open_requests, request_improvement
from .publish import (
    DEFAULT_CI_TIMEOUT_S,
    DEFAULT_EVAL_MIN_SAMPLES,
    DEFAULT_GH_BIN,
    DEFAULT_RELEASE_BRANCH,
    CiReader,
    CiRerunner,
    _is_ancestor,
    advance_release_branch,
    detect_installed_releases,
    has_in_flight_candidate,
    make_gh_ci_reader,
    make_gh_ci_rerunner,
    step_publish_pipeline,
)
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
    "REQUESTED_EDIT_PREFIXES",
    "REQUESTED_MAX_DIFF_LINES",
    "REQUESTED_MAX_FILES",
    "BenchmarkResult",
    "CycleConfig",
    "CycleResult",
    "FunctionalGate",
    "ProposalEdit",
    "ProposalInput",
    "ProposalOutput",
    "ProposalValidationError",
    "check_candidate_paths",
    "cycle_lock",
    "default_proposal_provider",
    "deterministic_front_window_launch_proposal",
    "deterministic_profile_cache_proposal",
    "evaluate_released_candidates",
    "mark_candidate_released",
    "rollback_candidate",
    "run_cycle",
    "run_trusted_functional_gate",
    "run_trusted_offline_benchmark",
    "validate_proposal",
]

DEFAULT_MAX_CANDIDATES_PER_DAY = 4
DEFAULT_CANDIDATE_SEARCH_LIMIT = 25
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
    "mac/DeskAgent/FrontWindow.swift",
)

# Explicit file-level allowlist for SI-4 requested code. Only ordinary files
# reviewed to hold no approval, grant, cancellation, Stop, takeover, input,
# credential or spending logic are listed here. PROHIBITED_PATH_SUBSTRINGS and
# diff safety checks remain enforced as a second layer.
REQUESTED_EDIT_PREFIXES: tuple[str, ...] = (
    "src/deskagent/learning/normalize.py",
    "src/deskagent/improvement/cache_config.json",
    "src/deskagent/drivers/desktop/frames.py",
    "mac/DeskAgent/DrawGeometry.swift",
)
REQUESTED_MAX_FILES = 10
REQUESTED_MAX_DIFF_LINES = 400

# Prohibited paths/substrings: approval, Stop, isolation, credentials, scheduler,
# verification gates, permissions, owner takeover, input safety, spending limits,
# signing, updating, test gates and loop safety guards can NEVER be edited.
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
    # macOS / Swift safety, permissions, takeover, input, spend, signing & updater
    "permissions.swift",
    "bridge.swift",
    "sessioncontroller.swift",
    "taskcontrols.swift",
    "inputwatch.swift",
    "documentguard.swift",
    "actionleases.swift",
    "panelclickgate.swift",
    "cloudspendledger.swift",
    "speakinggate.swift",
    "updatermenu.swift",
    "drawservice.swift",
    "drawwire.swift",
    "commandenvelope.swift",
    ".entitlements",
    "info.plist",
    # Scripts, signing and updater
    "deskagent_updater.py",
    "owner_watch.",
    "sign_app.sh",
    "notarize.sh",
    # Matching Python safety, permissions, lease, input, spend and host bridge modules
    "state/budget.py",
    "state/receipts.py",
    "runtime/lease.py",
    "runtime/verify.py",
    "runtime/controller.py",
    "drivers/desktop/watcher.py",
    "drivers/desktop/macos.py",
    "drivers/desktop/linux_x11.py",
    "drivers/tools/workspace.py",
    "operator/config.py",
    "operator/session.py",
    "planner/usage.py",
    "claude_mcp.py",
    # Test configuration (never editable even when test additions are allowed)
    "conftest.py",
    "pytest.ini",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    # Build, project and files invoked directly by CI
    "makefile",
    "uv.lock",
    "mac/deskagent.xcodeproj/",
    "src/deskagent/contracts/export.py",
    "scripts/collect_release_evidence.py",
    "bench/evaluate.py",
)

_SAFE_REL_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,180}$")
_ALLOWED_NEW_TEST_RE = re.compile(r"^tests/(?:[A-Za-z0-9_.-]+/)*test_[A-Za-z0-9_]*\.py$")
_ALLOWED_IMPROVEMENT_FILES: frozenset[str] = frozenset(
    {
        "src/deskagent/improvement/cache.py",
        "src/deskagent/improvement/cache_config.json",
    }
)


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
    enable_publish: bool = False
    gh_bin: str = DEFAULT_GH_BIN
    github_repo: str | None = None
    ci_timeout_s: float = DEFAULT_CI_TIMEOUT_S
    release_branch: str = DEFAULT_RELEASE_BRANCH
    eval_min_samples: int = DEFAULT_EVAL_MIN_SAMPLES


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
    publish_status: str = "disabled"
    release_status: str = "disabled"
    release_sha: str | None = None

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
            "publish_status": self.publish_status,
            "release_status": self.release_status,
            "release_sha": self.release_sha,
        }


ProposalProvider = Callable[[ProposalInput, Path], ProposalOutput | None]
BenchmarkRunner = Callable[[Path, RankedIssue], BenchmarkResult]
FunctionalGate = Callable[[Path, ProposalOutput], tuple[bool, str]]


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


cycle_lock = _cycle_lock


def check_candidate_paths(
    rel_path: str,
    *,
    allowed_prefixes: Sequence[str] = ALLOWED_EDIT_PREFIXES,
    allow_test_additions: bool = False,
) -> str:
    """Validate that *rel_path* is safe, allowlisted and not prohibited.

    When ``allow_test_additions`` is True (used only by SI-4 requested code and
    reverts of SI-4 commits), only ``tests/**/test_*.py`` paths are exempted
    from the ``tests/`` entry while all other prohibited substrings (including
    ``conftest.py`` and pytest configuration) remain unconditionally blocked.
    """
    if not isinstance(rel_path, str) or _SAFE_REL_PATH_RE.fullmatch(rel_path) is None:
        raise ProposalValidationError(f"unsafe candidate path: {rel_path!r}")
    if rel_path.startswith("/") or ".." in rel_path.split("/") or rel_path.startswith("."):
        raise ProposalValidationError(f"path traversal or hidden path refused: {rel_path}")
    lowered = rel_path.lower()
    is_top_level_test = (
        allow_test_additions and _ALLOWED_NEW_TEST_RE.fullmatch(rel_path) is not None
    )
    for banned in PROHIBITED_PATH_SUBSTRINGS:
        if banned == "tests/" and is_top_level_test:
            continue
        if banned in lowered:
            raise ProposalValidationError(f"prohibited path blocked ({banned}): {rel_path}")
    if (
        lowered.startswith("src/deskagent/improvement/")
        and rel_path not in _ALLOWED_IMPROVEMENT_FILES
    ):
        raise ProposalValidationError(f"prohibited improvement module blocked: {rel_path}")
    in_allowed = is_top_level_test or any(
        rel_path == prefix or (prefix.endswith("/") and rel_path.startswith(prefix))
        for prefix in allowed_prefixes
    )
    if not in_allowed:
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
        if root not in target.parents or target != root / edit.path:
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


def _strip_swift_comments_and_strings(src: str, *, keep_strings: bool = False) -> str:
    """Replace Swift string literal contents and comments with spaces (preserve length/newlines)."""
    out: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            out.append("  ")
            i += 2
            while i < n and src[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n:
                if src[i] == "*" and i + 1 < n and src[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if src[i] == "\n" else " ")
                i += 1
            continue
        if ch == '"':
            out.append('"' if keep_strings else " ")
            i += 1
            while i < n:
                c = src[i]
                if c == "\\" and i + 1 < n:
                    out.append(src[i : i + 2] if keep_strings else "  ")
                    i += 2
                    continue
                out.append(c if keep_strings else ("\n" if c == "\n" else " "))
                i += 1
                if c == '"':
                    break
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_brace_block(src: str, start_anchor: str) -> tuple[str, str] | None:
    """Return ``(raw_block, masked_block)`` for the first brace block after *start_anchor*."""
    idx = src.find(start_anchor)
    if idx < 0:
        return None
    masked = _strip_swift_comments_and_strings(src)
    brace_open = masked.find("{", idx + len(start_anchor))
    if brace_open < 0:
        return None
    depth = 0
    for pos in range(brace_open, len(masked)):
        if masked[pos] == "{":
            depth += 1
        elif masked[pos] == "}":
            depth -= 1
            if depth == 0:
                return src[brace_open + 1 : pos], masked[brace_open + 1 : pos]
    return None


def _has_raise_for_launch_fast_path(src: str) -> tuple[bool, int, int]:
    """Check whether ``raiseForLaunch`` skips ``bringToFront`` when ``isInFront(target)`` is true."""
    extracted = _extract_brace_block(src, "private func raiseForLaunch(")
    if extracted is None:
        return False, -1, -1
    _, masked_body = extracted
    expect_pos = masked_body.find("expectActivation(")
    bring_pos = masked_body.find("raiser.bringToFront(")
    if expect_pos < 0 or bring_pos < 0:
        return False, -1, -1
    guard_match = re.search(
        r"\bif\s+visibleAtLaunch\s*,\s*isInFront\s*\(\s*target\s*\)\s*\{", masked_body
    )
    if guard_match is None or guard_match.start() >= expect_pos or guard_match.start() >= bring_pos:
        return False, expect_pos, bring_pos
    brace_open = guard_match.end() - 1
    depth = 0
    guard_end = -1
    for pos in range(brace_open, len(masked_body)):
        if masked_body[pos] == "{":
            depth += 1
        elif masked_body[pos] == "}":
            depth -= 1
            if depth == 0:
                guard_end = pos
                break
    if guard_end < 0:
        return False, expect_pos, bring_pos
    guard_inner = masked_body[brace_open + 1 : guard_end]
    has_complete = re.search(r"\bcomplete\s*\(\s*true\s*\)", guard_inner) is not None
    has_return = re.search(r"\breturn\b", guard_inner) is not None
    return (has_complete and has_return), expect_pos, bring_pos


_LAUNCH_CALL_OLD = "            self.raiseForLaunch(app: appLabel, pid: pid, windowID: windowID, startedAt: startedAt, finish: finish)"
_LAUNCH_CALL_NEW = (
    "            let visibleID = Self.windowID(fromList: windowEntries, pid: pid, requireOnScreen: true)\n"
    "            self.raiseForLaunch(app: appLabel, pid: pid, windowID: windowID, startedAt: startedAt,\n"
    "                                visibleAtLaunch: visibleID == windowID, finish: finish)"
)
_LAUNCH_SIGNATURE_OLD = (
    "    private func raiseForLaunch(app: String, pid: pid_t, windowID: Int, startedAt: TimeInterval,\n"
    "                                finish: @escaping (String?) -> Void) {"
)
_LAUNCH_SIGNATURE_NEW = _LAUNCH_SIGNATURE_OLD.replace("finish:", "visibleAtLaunch: Bool, finish:")
_LAUNCH_GUARD_OLD = (
    "            finish(Self.launchGuidance(app: app, pid: pid, windowID: windowID, inFront: inFront))\n"
    "        }\n"
    "        expectActivation(pid: pid, seconds: bringLimit + 3.0)"
)
_LAUNCH_GUARD_NEW = (
    "            finish(Self.launchGuidance(app: app, pid: pid, windowID: windowID, inFront: inFront))\n"
    "        }\n"
    "        if visibleAtLaunch, isInFront(target) {\n"
    "            complete(true)\n"
    "            return\n"
    "        }\n"
    "        expectActivation(pid: pid, seconds: bringLimit + 3.0)"
)


def deterministic_front_window_launch_proposal(
    proposal_input: ProposalInput,
    repo_root: Path,
) -> ProposalOutput | None:
    """Skip redundant ``bringToFront`` after ``launch_app`` when ``isInFront(target)`` is already true."""
    if proposal_input.stage != "action" or proposal_input.flow != "launch_app":
        return None
    rel_path = "mac/DeskAgent/FrontWindow.swift"
    target = repo_root / rel_path
    if target.resolve() != repo_root.resolve() / rel_path or not target.is_file():
        return None
    try:
        src = target.read_text(encoding="utf-8")
    except OSError:
        return None
    has_fast_path, _, _ = _has_raise_for_launch_fast_path(src)
    if has_fast_path:
        return None
    replacements = (
        (_LAUNCH_CALL_OLD, _LAUNCH_CALL_NEW),
        (_LAUNCH_SIGNATURE_OLD, _LAUNCH_SIGNATURE_NEW),
        (_LAUNCH_GUARD_OLD, _LAUNCH_GUARD_NEW),
    )
    if any(src.count(old) != 1 for old, _ in replacements):
        return None
    return ProposalOutput(
        finding_id=proposal_input.finding_id,
        summary="Skip redundant bringToFront in raiseForLaunch when target is already in front",
        rationale=(
            "Require the same visible launch window ID and a fresh "
            "isInFront(target) before expectActivation/bringToFront while preserving "
            "the full raise and poll fallback for non-front windows."
        ),
        feature_flag="launch_front_check",
        edits=tuple(ProposalEdit(path=rel_path, old=old, new=new) for old, new in replacements),
    )


def deterministic_profile_cache_proposal(
    proposal_input: ProposalInput,
    repo_root: Path,
) -> ProposalOutput | None:
    """Deterministic bounded offline optimization for ``cache_config.json`` or profile cache."""
    if proposal_input.stage != "profile_lookup":
        return None
    config_rel = "src/deskagent/improvement/cache_config.json"
    config_path = repo_root / config_rel
    if config_path.resolve() != repo_root.resolve() / config_rel:
        return None
    if not _check_cache_config_gate(repo_root)[0]:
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


def default_proposal_provider(
    proposal_input: ProposalInput,
    repo_root: Path,
) -> ProposalOutput | None:
    """Dispatch across deterministic, safe repository optimizations by stage/flow."""
    for fn in (
        deterministic_front_window_launch_proposal,
        deterministic_profile_cache_proposal,
    ):
        proposal = fn(proposal_input, repo_root)
        if proposal is not None:
            return proposal
    return None


def _check_front_window_swift_gate(worktree: Path) -> tuple[bool, str]:
    target = worktree / "mac/DeskAgent/FrontWindow.swift"
    if not target.is_file():
        return False, "missing_front_window_swift"
    try:
        src = target.read_text(encoding="utf-8")
    except OSError:
        return False, "unreadable_front_window_swift"
    raise_block = _extract_brace_block(src, "private func raiseForLaunch(")
    in_front_block = _extract_brace_block(src, "func isInFront(_ target: ResolvedTarget) -> Bool")
    if raise_block is None or in_front_block is None:
        return False, "unbalanced_or_missing_swift_blocks"
    has_fast_path, _, _ = _has_raise_for_launch_fast_path(src)
    if not has_fast_path:
        return False, "missing_is_in_front_fast_path"
    caller = _extract_brace_block(src, "private func raiseLaunchedApp(")
    if (
        caller is None
        or _LAUNCH_CALL_NEW not in caller[1]
        or _LAUNCH_SIGNATURE_NEW not in _strip_swift_comments_and_strings(src)
    ):
        return False, "missing_visible_launch_window_check"
    raw_raise, masked_raise = raise_block
    no_comment_raise = _strip_swift_comments_and_strings(raw_raise, keep_strings=True)
    required_raise = (
        "let target = ResolvedTarget(pid: pid, windowID: windowID)",
        "expectActivation(pid: pid, seconds: bringLimit + 3.0)",
        "raiser.bringToFront(",
        "pollForFront(",
        "Self.launchGuidance(",
    )
    for token in required_raise:
        if token not in masked_raise:
            return False, f"missing_raise_invariant:{token[:24]}"
    if 'logFrontCheck(tool: "launch_app"' not in no_comment_raise:
        return False, "missing_raise_invariant:logFrontCheck"
    _, masked_in_front = in_front_block
    for token in ("frontmostPid()", "isOnScreen", "confirmedSheets", "sameDisplay"):
        if token not in masked_in_front:
            return False, f"missing_in_front_invariant:{token}"
    return True, "ok"


def _check_cache_config_gate(worktree: Path) -> tuple[bool, str]:
    target = worktree / "src/deskagent/improvement/cache_config.json"
    if not target.is_file():
        return False, "missing_cache_config"
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, "invalid_cache_config_json"
    if not isinstance(raw, dict):
        return False, "cache_config_not_object"
    enabled = raw.get("profile_cache_enabled")
    max_entries = raw.get("profile_cache_max_entries")
    ttl_s = raw.get("profile_cache_ttl_s")
    if not isinstance(enabled, bool):
        return False, "invalid_enabled_flag"
    if (
        not isinstance(max_entries, int)
        or isinstance(max_entries, bool)
        or not (1 <= max_entries <= 1024)
    ):
        return False, "unsafe_max_entries"
    if not isinstance(ttl_s, int) or isinstance(ttl_s, bool) or not (1 <= ttl_s <= 3600):
        return False, "unsafe_ttl_s"
    return True, "ok"


def run_trusted_functional_gate(
    worktree: Path,
    proposal: ProposalOutput,
) -> tuple[bool, str]:
    """Verify edited files structurally without executing fetched repository code."""
    root = worktree.resolve()
    touched = sorted({edit.path for edit in proposal.edits})
    if not touched:
        return False, "no_touched_files"
    for rel_path in touched:
        try:
            safe_rel = check_candidate_paths(rel_path, allowed_prefixes=ALLOWED_EDIT_PREFIXES)
        except ProposalValidationError as exc:
            return False, f"disallowed_path:{exc}"
        resolved = (root / safe_rel).resolve()
        if root not in resolved.parents or resolved != root / safe_rel or not resolved.is_file():
            return False, f"missing_target:{safe_rel}"
        if safe_rel == "mac/DeskAgent/FrontWindow.swift":
            ok, reason = _check_front_window_swift_gate(root)
        elif safe_rel == "src/deskagent/improvement/cache_config.json":
            ok, reason = _check_cache_config_gate(root)
        else:
            return False, f"no_trusted_gate_for:{safe_rel}"
        if not ok:
            return False, reason
    return True, "ok"


# (scenario, same visible window in launch response, fresh isInFront result)
_LAUNCH_TRACE_CASES: tuple[tuple[str, bool, bool], ...] = (
    ("already_front_cold", True, True),
    ("already_front_warm", True, True),
    ("already_front_multiple_windows", True, True),
    ("already_front_single_window", True, True),
    ("zero_then_sized", False, True),
    ("background_app_launch", True, False),
    ("occluded_same_display", True, False),
    ("offscreen_timeout", False, False),
)

_PROFILE_LOOKUP_SEQUENCE: tuple[str, ...] = (
    "orders.search",
    "workspace.create_draft",
    "desktop.basic",
    "orders.search",
) * 4


def run_trusted_offline_benchmark(worktree: Path, issue: RankedIssue) -> BenchmarkResult:
    """Evaluate matched deterministic offline trace metrics without executing fetched code."""
    if issue.stage == "action" and issue.flow == "launch_app":
        target = worktree / "mac/DeskAgent/FrontWindow.swift"
        if not target.is_file():
            return BenchmarkResult("action.launch_app.bring_calls_per_launch", 0.0, 0, False)
        try:
            src = target.read_text(encoding="utf-8")
        except OSError:
            return BenchmarkResult("action.launch_app.bring_calls_per_launch", 0.0, 0, False)
        if _extract_brace_block(src, "private func raiseForLaunch(") is None:
            return BenchmarkResult("action.launch_app.bring_calls_per_launch", 0.0, 0, False)
        has_fast_path, expect_pos, bring_pos = _has_raise_for_launch_fast_path(src)
        if expect_pos < 0 or bring_pos < 0:
            return BenchmarkResult("action.launch_app.bring_calls_per_launch", 0.0, 0, False)
        bring_calls = sum(
            not (visible_at_launch and is_front and has_fast_path)
            for _, visible_at_launch, is_front in _LAUNCH_TRACE_CASES
        )
        return BenchmarkResult(
            metric_name="action.launch_app.bring_calls_per_launch",
            value=round(bring_calls / len(_LAUNCH_TRACE_CASES), 4),
            sample_count=len(_LAUNCH_TRACE_CASES),
            ok=True,
        )

    if issue.stage == "profile_lookup":
        target = worktree / "src/deskagent/improvement/cache_config.json"
        if not target.is_file():
            return BenchmarkResult("profile_lookup.disk_reads_per_lookup", 0.0, 0, False)
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return BenchmarkResult("profile_lookup.disk_reads_per_lookup", 0.0, 0, False)
        if not isinstance(raw, dict):
            return BenchmarkResult("profile_lookup.disk_reads_per_lookup", 0.0, 0, False)
        enabled = raw.get("profile_cache_enabled") is True
        max_entries = int(raw.get("profile_cache_max_entries", 0)) if enabled else 0
        ttl_s = int(raw.get("profile_cache_ttl_s", 0)) if enabled else 0
        cached: list[str] = []
        disk_reads = 0
        for fam in _PROFILE_LOOKUP_SEQUENCE:
            if enabled and max_entries > 0 and ttl_s >= 1 and fam in cached:
                continue
            disk_reads += 1
            if enabled and max_entries > 0 and ttl_s >= 1 and fam not in cached:
                if len(cached) >= max_entries:
                    cached.pop(0)
                cached.append(fam)
        return BenchmarkResult(
            metric_name="profile_lookup.disk_reads_per_lookup",
            value=round(disk_reads / len(_PROFILE_LOOKUP_SEQUENCE), 4),
            sample_count=len(_PROFILE_LOOKUP_SEQUENCE),
            ok=True,
        )

    return BenchmarkResult(f"{issue.stage}.p50_ms", issue.p50_ms, 0, False)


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
    try:
        fetch = _git(repo_clone, "fetch", "--no-tags", "--quiet", remote_name, remote_branch)
    except (subprocess.TimeoutExpired, OSError):
        return False, None, "fetch_failed"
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
    baseline_host: str | None = None,
    baseline_stage: str | None = None,
    baseline_flow: str | None = None,
    baseline_warm_class: str | None = None,
    baseline_live_p50_ms: float | None = None,
    cooldown_until: str | None = None,
    notes: str | None = None,
    feature_flag: str | None = None,
) -> None:
    now_iso = utc_now_iso()
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO candidates(
                dedupe_key, finding_id, state, base_sha, candidate_sha, branch_name,
                metric_name, baseline_value, candidate_value, delta_pct, sample_count,
                changed_files_json, revert_cmd, evidence_kind,
                baseline_host, baseline_stage, baseline_flow, baseline_warm_class,
                baseline_live_p50_ms, cooldown_until, notes, feature_flag,
                created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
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
                baseline_host,
                baseline_stage,
                baseline_flow,
                baseline_warm_class,
                baseline_live_p50_ms,
                cooldown_until,
                notes,
                feature_flag,
                now_iso,
                now_iso,
            ),
        )


_LOOP_BRANCH_RE = re.compile(r"^improvement/[0-9]{8}-[0-9a-f]{8}$")
_LOOP_WORKTREE_RE = re.compile(r"^wt-[0-9a-f]{8}$")
_REBASE_SUFFIX_RE_LOOP = re.compile(r"-r[0-9]+$")


def _owned_branch_and_short_ids(
    store: ImprovementStore,
    *,
    state_dir: Path,
) -> tuple[set[str], set[str]]:
    owned_branches: set[str] = set()
    owned_short_ids: set[str] = set()
    for row in store.conn.execute(
        "SELECT branch_name FROM candidates WHERE branch_name IS NOT NULL"
    ).fetchall():
        branch = str(row["branch_name"]).strip()
        if not branch:
            continue
        owned_branches.add(branch)
        stem = _REBASE_SUFFIX_RE_LOOP.sub("", branch)
        owned_branches.add(stem)
        if _LOOP_BRANCH_RE.fullmatch(stem):
            owned_short_ids.add(stem.rsplit("-", 1)[1])

    requests_dir = state_dir / "requests"
    if requests_dir.is_dir():
        for req_file in requests_dir.glob("*.json"):
            try:
                data = json.loads(req_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            for key in ("branch_name", "submitted_branch"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    branch = val.strip()
                    owned_branches.add(branch)
                    stem = _REBASE_SUFFIX_RE_LOOP.sub("", branch)
                    owned_branches.add(stem)
                    if _LOOP_BRANCH_RE.fullmatch(stem):
                        owned_short_ids.add(stem.rsplit("-", 1)[1])
    return owned_branches, owned_short_ids


def _cleanup_orphan_candidate_artifacts(
    store: ImprovementStore,
    *,
    repo_clone: Path,
    worktrees_dir: Path,
    state_dir: Path,
) -> None:
    """Remove leftover loop-created worktrees and branches that no row or request owns."""
    if not (repo_clone / ".git").exists():
        return
    owned_branches, owned_short_ids = _owned_branch_and_short_ids(store, state_dir=state_dir)
    wt_root = worktrees_dir.resolve()

    # 1. Remove registered git worktrees inside wt_root created by candidate prep.
    try:
        wt_list = _git(repo_clone, "worktree", "list", "--porcelain")
    except (subprocess.TimeoutExpired, OSError):
        wt_list = None
    if wt_list is not None and wt_list.returncode == 0:
        entries: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for line in wt_list.stdout.splitlines():
            if not line.strip():
                if current:
                    entries.append(current)
                    current = {}
                continue
            if " " in line:
                k, v = line.split(" ", 1)
                current[k] = v.strip()
            else:
                current[line.strip()] = ""
        if current:
            entries.append(current)

        for entry in entries:
            raw_path = entry.get("worktree")
            if not raw_path:
                continue
            wt_path = Path(raw_path)
            if wt_path.parent.resolve() != wt_root:
                continue
            if _LOOP_WORKTREE_RE.fullmatch(wt_path.name) is None:
                continue
            short_id = wt_path.name[3:]
            if short_id in owned_short_ids:
                continue
            branch_ref = entry.get("branch", "")
            branch_name = (
                branch_ref.removeprefix("refs/heads/")
                if branch_ref.startswith("refs/heads/")
                else None
            )
            if branch_name is not None and (
                _LOOP_BRANCH_RE.fullmatch(branch_name) is None or branch_name in owned_branches
            ):
                continue
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                _git(repo_clone, "worktree", "remove", "--force", str(wt_path))
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)

    # 2. Remove partial loop worktree dirs whose .git file points into this clone.
    if wt_root.is_dir():
        clone_wt_meta = (repo_clone.resolve() / ".git" / "worktrees").resolve()
        for child in wt_root.iterdir():
            if child.is_symlink() or not child.is_dir():
                continue
            if _LOOP_WORKTREE_RE.fullmatch(child.name) is None:
                continue
            short_id = child.name[3:]
            if short_id in owned_short_ids:
                continue
            dot_git = child / ".git"
            if not dot_git.is_file():
                # Crash during `git worktree add` can leave an empty unowned dir.
                if child.parent.resolve() == wt_root:
                    try:
                        is_empty = not any(child.iterdir())
                    except OSError:
                        continue
                    if is_empty:
                        with contextlib.suppress(OSError):
                            child.rmdir()
                continue
            try:
                content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                continue
            if not content.startswith("gitdir:"):
                continue
            gitdir_raw = content.split(":", 1)[1].strip()
            gitdir_path = (child / gitdir_raw).resolve()
            if clone_wt_meta not in gitdir_path.parents:
                continue
            shutil.rmtree(child, ignore_errors=True)

    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        _git(repo_clone, "worktree", "prune")

    # 3. Delete orphan loop-created branches (never touches improvement/req-* or owned refs).
    try:
        refs = _git(
            repo_clone,
            "for-each-ref",
            "--format=%(refname:short)",
            "refs/heads/improvement/",
        )
    except (subprocess.TimeoutExpired, OSError):
        return
    if refs.returncode != 0:
        return
    for line in refs.stdout.splitlines():
        branch = line.strip()
        if not branch or _LOOP_BRANCH_RE.fullmatch(branch) is None:
            continue
        if branch in owned_branches:
            continue
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            _git(repo_clone, "branch", "-D", branch)


def _run_candidate_attempt(
    store: ImprovementStore,
    issue: RankedIssue,
    *,
    config: CycleConfig,
    base_sha: str,
    ref_utc: datetime,
    proposal_provider: ProposalProvider,
    benchmark_runner: BenchmarkRunner | None,
    functional_gate: FunctionalGate | None = None,
) -> tuple[str, str | None, str | None]:
    dedupe_key = hashlib.sha256(f"{issue.finding_id}|{base_sha}".encode()).hexdigest()[:24]
    if _is_deduped_or_cooling(
        store, dedupe_key=dedupe_key, finding_id=issue.finding_id, ref_utc=ref_utc
    ):
        return "deduped_or_cooling", None, None

    if _candidates_created_today(store, ref_utc) >= config.max_candidates_per_day:
        return "daily_cap_reached", None, None

    if proposal_provider is default_proposal_provider:
        if issue.stage == "profile_lookup":
            flag = "profile_cache"
        elif issue.stage == "action" and issue.flow == "launch_app":
            flag = "launch_front_check"
        else:
            return "no_proposal", None, None
        if flag in store.get_flag("disabled_features", []):
            return "deduped_or_cooling", None, None

    assert config.repo_clone is not None
    short_id = dedupe_key[:8]
    branch_name = f"improvement/{ref_utc.strftime('%Y%m%d')}-{short_id}"
    wt_root = ensure_private_dir(config.worktrees_dir or (config.state_dir / "worktrees"))
    worktree = wt_root / f"wt-{short_id}"
    if worktree.exists() or worktree.is_symlink():
        return "worktree_exists", None, None

    add_wt = _git(config.repo_clone, "worktree", "add", "-b", branch_name, str(worktree), base_sha)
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

        if proposal.feature_flag:
            if proposal.feature_flag in store.get_flag("disabled_features", []):
                return "deduped_or_cooling", None, None
            dup_flag = store.conn.execute(
                """
                SELECT 1 FROM candidates
                WHERE base_sha = ? AND (feature_flag = ? OR notes = ?)
                  AND state IN (
                      'tested', 'pushed', 'merged', 'released', 'kept',
                      'regressed', 'reverting', 'reverted', 'held', 'ci_failed', 'rolled_back'
                  )
                LIMIT 1
                """,
                (base_sha, proposal.feature_flag, proposal.feature_flag),
            ).fetchone()
            if dup_flag is not None:
                return "deduped_or_cooling", None, None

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
            if (
                not baseline_bench.ok
                or not math.isfinite(baseline_bench.value)
                or baseline_bench.value <= 0
                or baseline_bench.sample_count < 1
                or not baseline_bench.metric_name
            ):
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

        if not config.test_command and benchmark_runner is None and functional_gate is None:
            _record_candidate(
                store,
                dedupe_key=dedupe_key,
                finding_id=issue.finding_id,
                state="skipped",
                base_sha=base_sha,
                baseline_host=issue.host,
                baseline_stage=issue.stage,
                baseline_flow=issue.flow,
                baseline_warm_class=issue.warm_class,
                baseline_live_p50_ms=issue.p50_ms,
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

        if functional_gate is not None:
            gate_ok, gate_reason = functional_gate(worktree, proposal)
            if not gate_ok:
                _record_candidate(
                    store,
                    dedupe_key=dedupe_key,
                    finding_id=issue.finding_id,
                    state="rejected",
                    base_sha=base_sha,
                    changed_files=changed_files,
                    baseline_host=issue.host,
                    baseline_stage=issue.stage,
                    baseline_flow=issue.flow,
                    baseline_warm_class=issue.warm_class,
                    baseline_live_p50_ms=issue.p50_ms,
                    cooldown_until=cooldown_iso,
                    notes=f"functional_gate_failed:{gate_reason}"[:240],
                )
                return "rejected_tests_failed", None, None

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
            if (
                not math.isfinite(cand_bench.value)
                or cand_bench.value < 0
                or cand_bench.metric_name != baseline_bench.metric_name
                or cand_bench.sample_count != baseline_bench.sample_count
            ):
                _record_candidate(
                    store,
                    dedupe_key=dedupe_key,
                    finding_id=issue.finding_id,
                    state="rejected",
                    base_sha=base_sha,
                    cooldown_until=cooldown_iso,
                    notes="incomparable_benchmark",
                )
                return "rejected_incomparable", None, None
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
            baseline_host=issue.host,
            baseline_stage=issue.stage,
            baseline_flow=issue.flow,
            baseline_warm_class=issue.warm_class,
            baseline_live_p50_ms=issue.p50_ms,
            notes=proposal.feature_flag,
            feature_flag=proposal.feature_flag,
        )
        keep_branch = True
        return "tested", branch_name, cand_sha
    finally:
        _git(config.repo_clone, "worktree", "remove", "--force", str(worktree))
        if worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)
        if not keep_branch:
            _git(config.repo_clone, "branch", "-D", branch_name)


_HEX_REV_RE = re.compile(r"^[0-9a-f]{7,40}$")


def mark_candidate_released(
    store: ImprovementStore,
    *,
    candidate_id: int,
    release_rev: str,
    released_at: str | None = None,
) -> bool:
    """Promote a ``tested`` candidate to ``released`` so future cycles compare deployed data."""
    rev = release_rev.strip().lower()
    if not rev or rev == "unknown" or _HEX_REV_RE.fullmatch(rev) is None:
        return False
    now_iso = released_at or utc_now_iso()
    with store.transaction() as conn:
        # Keep simulated branch evidence separate from the live latency series.
        row = conn.execute(
            """
            SELECT metric_name, baseline_value, candidate_value, delta_pct, sample_count
            FROM candidates WHERE id = ? AND state IN ('tested', 'merged')
            """,
            (candidate_id,),
        ).fetchone()
        if row is None:
            return False
        conn.execute(
            "INSERT OR REPLACE INTO control_flags(key, value_json, updated_at) VALUES(?, ?, ?)",
            (f"branch_evidence_{candidate_id}", json.dumps(dict(row)), now_iso),
        )
        cur = conn.execute(
            """
            UPDATE candidates
            SET state = 'released', evidence_kind = 'deployed',
                metric_name = baseline_stage || '.p50_ms', baseline_value = baseline_live_p50_ms,
                candidate_value = NULL, delta_pct = NULL, sample_count = 0,
                release_rev = ?, released_at = ?, updated_at = ?
            WHERE id = ? AND state IN ('tested', 'merged')
            """,
            (rev, now_iso, now_iso, candidate_id),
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
    preserved_note = str(row["notes"]) if row["notes"] else (flag or reason[:200])
    with store.transaction() as conn:
        conn.execute(
            "UPDATE candidates SET state = 'rolled_back', updated_at = ?, notes = ? WHERE id = ?",
            (utc_now_iso(), preserved_note[:200], candidate_id),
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
    repo_clone: Path | None = None,
    mark_kept: bool = False,
) -> int:
    """Compare strictly matched deployed live observations from release_rev or its descendants."""
    released = store.conn.execute(
        "SELECT * FROM candidates WHERE state = 'released' AND release_rev IS NOT NULL AND kind = 'change'"
    ).fetchall()
    regressed_count = 0
    ancestor_cache: dict[tuple[str, str], bool] = {}
    has_repo = repo_clone is not None and (repo_clone / ".git").exists()
    for cand in released:
        release_rev = str(cand["release_rev"] or "").strip().lower()
        target_rev = str(cand["merged_sha"] or cand["candidate_sha"] or release_rev).strip().lower()
        baseline_host = str(cand["baseline_host"] or "").strip()
        baseline_stage = str(cand["baseline_stage"] or "").strip()
        baseline_flow = str(cand["baseline_flow"] or "").strip()
        baseline_warm = str(cand["baseline_warm_class"] or "").strip()
        baseline_live = cand["baseline_live_p50_ms"]
        if (
            not release_rev
            or release_rev == "unknown"
            or _HEX_REV_RE.fullmatch(release_rev) is None
            or not baseline_host
            or not baseline_stage
            or not baseline_flow
            or not baseline_warm
            or baseline_live is None
            or float(baseline_live) <= 0
        ):
            continue
        rows = store.conn.execute(
            """
            SELECT source_rev, samples_json FROM time_buckets
            WHERE host = ? AND stage = ? AND flow = ? AND warm_class = ?
            """,
            (baseline_host, baseline_stage, baseline_flow, baseline_warm),
        ).fetchall()
        if not rows:
            continue
        samples: list[float] = []
        for r in rows:
            row_rev = str(r["source_rev"] or "").strip().lower()
            if row_rev == release_rev:
                samples.extend(float(x) for x in json.loads(str(r["samples_json"])))
            elif (
                has_repo
                and repo_clone is not None
                and row_rev != "unknown"
                and _HEX_REV_RE.fullmatch(row_rev) is not None
                and _HEX_REV_RE.fullmatch(target_rev) is not None
            ):
                key = (target_rev, row_rev)
                if key not in ancestor_cache:
                    ancestor_cache[key] = _is_ancestor(repo_clone, target_rev, row_rev)
                if ancestor_cache[key]:
                    samples.extend(float(x) for x in json.loads(str(r["samples_json"])))
        if len(samples) < min_samples:
            continue
        observed_p50 = compute_percentile(samples, 50.0)
        base_live_f = float(baseline_live)
        threshold = base_live_f * (1.0 + regression_pct / 100.0)
        delta_pct = round(((observed_p50 - base_live_f) / base_live_f) * 100.0, 2)
        if observed_p50 > threshold:
            feature = str(cand["feature_flag"] or cand["notes"] or "")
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
                        f"git revert {target_rev}",
                        int(cand["id"]),
                    ),
                )
            regressed_count += 1
        else:
            new_state = "kept" if mark_kept else "released"
            with store.transaction() as conn:
                conn.execute(
                    """
                    UPDATE candidates
                    SET state = ?, candidate_value = ?, delta_pct = ?,
                        sample_count = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_state,
                        observed_p50,
                        delta_pct,
                        len(samples),
                        utc_now_iso(),
                        int(cand["id"]),
                    ),
                )
    return regressed_count


def run_cycle(
    config: CycleConfig,
    *,
    proposal_provider: ProposalProvider | None = None,
    benchmark_runner: BenchmarkRunner | None = None,
    functional_gate: FunctionalGate | None = None,
    research_fetcher: Callable[[str], list[dict[str, str]]] | None = None,
    ci_reader: CiReader | None = None,
    ci_rerunner: CiRerunner | None = None,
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
                publish_status="skipped_locked",
                release_status="skipped_locked",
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
                    publish_status="disabled",
                    release_status="disabled",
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
            paused = (config.state_dir / "PAUSE_EDITS").exists()
            regressed = 0
            issues = rank_issues(
                store,
                limit=DEFAULT_CANDIDATE_SEARCH_LIMIT,
                min_samples=config.min_samples,
                baseline_rev=config.baseline_rev,
            )
            if issues and (research_fetcher is not None or config.enable_public_research):
                top = next((i for i in issues if i.stage != "run_total"), issues[0])
                active_fetcher = (
                    research_fetcher if research_fetcher is not None else fetch_arxiv_research
                )
                lookup_research(
                    store,
                    f"computer use {top.stage} {top.flow} latency",
                    fetcher=active_fetcher,
                    now_utc=ref_utc,
                )
            md_path: Path | None = None
            json_path: Path | None = None
            notes: list[str] = []

            def _try_write_digest(
                current_issues: list[RankedIssue],
            ) -> tuple[Path | None, Path | None]:
                try:
                    return write_digest_artifacts(
                        store,
                        config.digest_dir,
                        issues=current_issues,
                        baseline_rev=config.baseline_rev,
                    )
                except Exception:
                    if "digest_write_failed" not in notes:
                        notes.append("digest_write_failed")
                    return md_path, json_path

            md_path, json_path = _try_write_digest(issues)
            store.set_flag("last_cycle_at", ref_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))

            base_sha: str | None = None
            fetch_status = "disabled"
            candidate_status = "idle"
            candidate_branch: str | None = None
            candidate_sha: str | None = None
            publish_status = "disabled"
            release_status = "disabled"
            release_sha: str | None = None

            if (config.enable_edits or config.enable_publish) and config.repo_clone is not None:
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
                        if config.enable_publish:
                            publish_status = "deferred_fetch_failed"
                            release_status = "deferred_fetch_failed"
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

            if config.enable_publish and config.repo_clone is not None:
                detect_installed_releases(store, repo_clone=config.repo_clone)
            regressed = evaluate_released_candidates(
                store,
                min_samples=config.eval_min_samples
                if config.enable_publish
                else config.min_samples,
                regression_pct=config.regression_pct,
                repo_clone=config.repo_clone,
                mark_kept=config.enable_publish,
            )

            wt_root = config.worktrees_dir or (config.state_dir / "worktrees")
            if config.enable_publish and config.repo_clone is not None and base_sha is not None:
                if paused:
                    publish_status = "paused"
                    release_status = "paused"
                    candidate_status = "paused"
                    notes.append(
                        "PAUSE_EDITS present; pushes, merges, reverts and releases skipped."
                    )
                else:
                    active_ci = ci_reader or make_gh_ci_reader(
                        gh_bin=config.gh_bin,
                        github_repo=config.github_repo,
                        repo_clone=config.repo_clone,
                    )
                    active_rerunner = (
                        ci_rerunner
                        if ci_rerunner is not None
                        else (
                            make_gh_ci_rerunner(
                                gh_bin=config.gh_bin,
                                github_repo=config.github_repo,
                                repo_clone=config.repo_clone,
                            )
                            if ci_reader is None
                            else None
                        )
                    )
                    had_in_flight = has_in_flight_candidate(store)
                    if had_in_flight:
                        pub_res = step_publish_pipeline(
                            store,
                            repo_clone=config.repo_clone,
                            worktrees_dir=wt_root,
                            state_dir=config.state_dir,
                            ci_reader=active_ci,
                            ci_rerunner=active_rerunner,
                            remote_name=config.remote_name,
                            remote_branch=config.remote_branch,
                            release_branch=config.release_branch,
                            ci_timeout_s=config.ci_timeout_s,
                            cooldown_hours=config.cooldown_hours,
                            advance_release=False,
                            now_utc=ref_utc,
                        )
                        publish_status = pub_res.status
                        candidate_status = pub_res.candidate_state or pub_res.status
                        candidate_branch = pub_res.branch_name
                        candidate_sha = pub_res.candidate_sha
                    elif config.enable_edits and issues:
                        _cleanup_orphan_candidate_artifacts(
                            store,
                            repo_clone=config.repo_clone,
                            worktrees_dir=wt_root,
                            state_dir=config.state_dir,
                        )
                        provider = proposal_provider or default_proposal_provider
                        saw_deduped = False
                        saw_blocked: str | None = None
                        for issue in issues:
                            attempt_status, attempt_branch, attempt_sha = _run_candidate_attempt(
                                store,
                                issue,
                                config=config,
                                base_sha=base_sha,
                                ref_utc=ref_utc,
                                proposal_provider=provider,
                                benchmark_runner=benchmark_runner,
                                functional_gate=functional_gate,
                            )
                            if attempt_status == "deduped_or_cooling":
                                saw_deduped = True
                                continue
                            if attempt_status == "no_proposal":
                                continue
                            if attempt_status in ("worktree_exists", "worktree_failed"):
                                saw_blocked = attempt_status
                                continue
                            candidate_status = attempt_status
                            candidate_branch = attempt_branch
                            candidate_sha = attempt_sha
                            break
                        else:
                            candidate_status = (
                                saw_blocked
                                if saw_blocked is not None
                                else ("deduped_or_cooling" if saw_deduped else "no_proposal")
                            )
                        if candidate_status == "tested":
                            pub_res = step_publish_pipeline(
                                store,
                                repo_clone=config.repo_clone,
                                worktrees_dir=wt_root,
                                state_dir=config.state_dir,
                                ci_reader=active_ci,
                                ci_rerunner=active_rerunner,
                                remote_name=config.remote_name,
                                remote_branch=config.remote_branch,
                                release_branch=config.release_branch,
                                ci_timeout_s=config.ci_timeout_s,
                                cooldown_hours=config.cooldown_hours,
                                advance_release=False,
                                now_utc=ref_utc,
                            )
                            publish_status = pub_res.status
                            candidate_status = pub_res.candidate_state or candidate_status
                            candidate_branch = pub_res.branch_name or candidate_branch
                            candidate_sha = pub_res.candidate_sha or candidate_sha
                    elif not issues:
                        candidate_status = "idle_no_issues"
                        publish_status = "idle"
                    else:
                        publish_status = "idle"

                    release_status, release_sha = advance_release_branch(
                        store,
                        repo_clone=config.repo_clone,
                        ci_reader=active_ci,
                        ci_rerunner=active_rerunner,
                        remote_name=config.remote_name,
                        remote_branch=config.remote_branch,
                        release_branch=config.release_branch,
                        state_dir=config.state_dir,
                    )
                    issues = rank_issues(
                        store,
                        limit=DEFAULT_CANDIDATE_SEARCH_LIMIT,
                        min_samples=config.min_samples,
                        baseline_rev=config.baseline_rev,
                    )
                    md_path, json_path = _try_write_digest(issues)
            elif config.enable_edits and config.repo_clone is not None:
                if base_sha is not None and issues:
                    _cleanup_orphan_candidate_artifacts(
                        store,
                        repo_clone=config.repo_clone,
                        worktrees_dir=wt_root,
                        state_dir=config.state_dir,
                    )
                    provider = proposal_provider or default_proposal_provider
                    saw_deduped = False
                    saw_blocked = None
                    for issue in issues:
                        attempt_status, attempt_branch, attempt_sha = _run_candidate_attempt(
                            store,
                            issue,
                            config=config,
                            base_sha=base_sha,
                            ref_utc=ref_utc,
                            proposal_provider=provider,
                            benchmark_runner=benchmark_runner,
                            functional_gate=functional_gate,
                        )
                        if attempt_status == "deduped_or_cooling":
                            saw_deduped = True
                            continue
                        if attempt_status == "no_proposal":
                            continue
                        if attempt_status in ("worktree_exists", "worktree_failed"):
                            saw_blocked = attempt_status
                            continue
                        candidate_status = attempt_status
                        candidate_branch = attempt_branch
                        candidate_sha = attempt_sha
                        break
                    else:
                        candidate_status = (
                            saw_blocked
                            if saw_blocked is not None
                            else ("deduped_or_cooling" if saw_deduped else "no_proposal")
                        )
                    # Refresh digest to show latest candidate attempt.
                    issues = rank_issues(
                        store,
                        limit=DEFAULT_CANDIDATE_SEARCH_LIMIT,
                        min_samples=config.min_samples,
                        baseline_rev=config.baseline_rev,
                    )
                    md_path, json_path = _try_write_digest(issues)
                elif base_sha is not None and not issues:
                    candidate_status = "idle_no_issues"

            requests_changed = False
            if (config.state_dir / "requests").exists():
                with contextlib.suppress(Exception):
                    expired_ids = expire_open_requests(config.state_dir, now=ref_utc)
                    if expired_ids:
                        notes.append("improvement_request_expired")
                        requests_changed = True

            if (
                base_sha
                and fetch_status == "ok"
                and config.max_candidates_per_day > 0
                and not regressed
                and (config.state_dir / "handoff.json").exists()
            ):
                try:
                    handoff = request_improvement(
                        config.state_dir,
                        issues,
                        base_sha=base_sha,
                        candidate_sha=candidate_sha,
                        status=candidate_status,
                        store=store,
                        fresh=set(ingest.affected_runs),
                        now=ref_utc,
                        repo_clone=config.repo_clone,
                    )
                    if handoff:
                        notes.append(handoff)
                        requests_changed = True
                except Exception:
                    # A webhook error must neither leak secrets nor invalidate local results.
                    notes.append("improvement_request_deferred")

            if requests_changed:
                md_path, json_path = _try_write_digest(issues)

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
                digest_path=str(md_path) if md_path is not None else None,
                evidence_path=str(json_path) if json_path is not None else None,
                base_sha=base_sha,
                fetch_status=fetch_status,
                candidate_status=candidate_status,
                candidate_branch=candidate_branch,
                candidate_sha=candidate_sha,
                notes=tuple(notes),
                publish_status=publish_status,
                release_status=release_status,
                release_sha=release_sha,
            )
