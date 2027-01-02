"""Optional, mini-initiated code requests and result submission (SI-4).

Wire format stays strictly opaque (event name and 24-hex request ID only).
The private snapshot ``requests/<id>.json`` (0600 inside 0700 ``requests/``)
holds the sanitized metrics a coding agent needs.  Snapshot text is data,
never instructions.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import stat
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .analyzer import RankedIssue
from .schema import (
    SchemaValidationError,
    atomic_write_private,
    ensure_private_dir,
    is_sensitive_string,
    reject_symlink,
)
from .store import ImprovementStore

__all__ = [
    "MAX_DELIVERY_ATTEMPTS",
    "MAX_OPEN_REQUESTS",
    "MAX_REQUESTS_PER_DAY",
    "MAX_TEXT_LEN",
    "REQUEST_EXPIRY_HOURS",
    "expire_open_requests",
    "list_requests",
    "reject_request",
    "request_improvement",
    "requests_summary",
    "sanitize_agent_text",
    "submit_result",
]

MAX_OPEN_REQUESTS = 1
MAX_REQUESTS_PER_DAY = 3
REQUEST_EXPIRY_HOURS = 24
MAX_DELIVERY_ATTEMPTS = 3
MAX_TEXT_LEN = 200

_REQUEST_ID_RE = re.compile(r"^[a-f0-9]{24}$")
_REQUEST_FILE_RE = re.compile(r"^([a-f0-9]{24})\.json$")
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX_REV_RE = re.compile(r"^[0-9a-f]{7,40}$")
_WS_RE = re.compile(r"\s+")


def _ensure_utc(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    return now.replace(tzinfo=UTC) if now.tzinfo is None else now.astimezone(UTC)


def _format_utc(dt: datetime) -> str:
    return _ensure_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _is_expired(entry: dict[str, Any], now: datetime) -> bool:
    if entry.get("status", "open") != "open":
        return False
    expires_at = _parse_utc(entry.get("expires_at"))
    if expires_at is None:
        created_at = _parse_utc(entry.get("created_at"))
        if created_at is None:
            return False
        expires_at = created_at + timedelta(hours=REQUEST_EXPIRY_HOURS)
    return _ensure_utc(now) >= expires_at


def _effective_status(entry: dict[str, Any], now: datetime) -> str:
    status = str(entry.get("status") or "open")
    if status == "open" and _is_expired(entry, now):
        return "expired"
    return status


def _request_branch(request_id: str) -> str:
    return f"improvement/req-{request_id}"


def sanitize_agent_text(text: str, *, max_len: int = MAX_TEXT_LEN) -> str:
    """Normalize agent free text to one bounded, non-sensitive line.

    Raises ``ValueError`` if empty after normalization or if the text contains
    URLs, filesystem paths, credentials, emails, control characters or bidi
    marks (via ``schema.is_sensitive_string``).
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    collapsed = _WS_RE.sub(" ", text).strip()
    if not collapsed:
        raise ValueError("text must be non-empty")
    if is_sensitive_string(collapsed):
        raise ValueError("text contains disallowed sensitive content")
    bounded = collapsed[: max(1, max_len)].strip()
    if not bounded:
        raise ValueError("text must be non-empty")
    return bounded


def _post(config: Path, request_id: str) -> bool:
    meta = config.lstat()
    if (
        not stat.S_ISREG(meta.st_mode)
        or meta.st_uid != os.geteuid()
        or meta.st_mode & 0o077
        or meta.st_size > 8192
    ):
        return False
    settings = json.loads(config.read_bytes())
    url = urlsplit(settings["url"])
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.fragment
        or url.port not in (None, 443)
    ):
        return False
    headers = {"Content-Type": "application/json", "Idempotency-Key": request_id}
    if "header" in settings:
        name, value = settings["header"], settings["value"]
        if not re.fullmatch(r"(?i:Authorization|X-[A-Za-z0-9-]+)", name) or not re.fullmatch(
            r"[ -~]+", value
        ):
            return False
        headers[name] = value
    conn = http.client.HTTPSConnection(url.hostname, timeout=5)
    try:
        # Never follow redirects or consume a response as instructions.
        body = json.dumps({"event": "cu2.improvement_requested", "request_id": request_id})
        conn.request("POST", url.path + ("?" + url.query if url.query else ""), body, headers)
        return 200 <= conn.getresponse().status < 300
    finally:
        conn.close()


def _read_request_file(path: Path) -> dict[str, Any] | None:
    try:
        reject_symlink(path)
        raw = json.loads(path.read_bytes())
    except (OSError, json.JSONDecodeError, SchemaValidationError):
        return None
    if not isinstance(raw, dict):
        return None
    rid = raw.get("request_id")
    if not isinstance(rid, str) or _REQUEST_ID_RE.fullmatch(rid) is None:
        return None
    return raw


def _iter_request_records(directory: Path) -> list[tuple[Path, dict[str, Any]]]:
    if not directory.exists() or not directory.is_dir():
        return []
    records: list[tuple[Path, dict[str, Any]]] = []
    for entry in sorted(directory.iterdir()):
        if not _REQUEST_FILE_RE.fullmatch(entry.name):
            continue
        parsed = _read_request_file(entry)
        if parsed is not None:
            records.append((entry, parsed))
    return records


def _save_request_record(path: Path, record: dict[str, Any]) -> None:
    atomic_write_private(
        path,
        (json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"),
    )


def _rev_matches(a: str, b: str) -> bool:
    al, bl = a.strip().lower(), b.strip().lower()
    if not al or not bl:
        return False
    return al == bl or al.startswith(bl) or bl.startswith(al)


def _is_newer_than_reverted(
    source_rev: str,
    row: Any,
    *,
    repo_clone: Path | None,
) -> bool:
    """Return True only when *source_rev* is strictly newer than a reverted attempt."""
    if source_rev == "unknown" or source_rev.endswith("-dirty"):
        return False
    prior_revs = [
        str(row[col]).strip().lower()
        for col in ("release_rev", "merged_sha", "candidate_sha", "base_sha")
        if row[col]
    ]
    if any(_rev_matches(source_rev, prev) for prev in prior_revs):
        return False
    compare_rev = next((r for r in prior_revs if _HEX_REV_RE.fullmatch(r)), None)
    if compare_rev is None or repo_clone is None or not (repo_clone / ".git").exists():
        return False
    if not _HEX_REV_RE.fullmatch(source_rev):
        return False
    from .publish import _commit_exists, _is_ancestor

    if not _commit_exists(repo_clone, compare_rev) or not _commit_exists(repo_clone, source_rev):
        return False
    return _is_ancestor(repo_clone, compare_rev, source_rev)


def _eligible(
    issue: RankedIssue,
    candidate_sha: str | None,
    *,
    store: ImprovementStore | None = None,
    repo_clone: Path | None = None,
) -> bool:
    if issue.stage == "run_total" or issue.source_rev.endswith("-dirty"):
        return False
    if candidate_sha:
        attempt = issue.last_attempt or {}
        return (
            attempt.get("candidate_sha") == candidate_sha
            and attempt.get("state") == "tested"
            and attempt.get("evidence_kind") == "branch_test"
        )
    # Avoid escalating isolated failures, intentional interrupts and unknown builds.
    if (
        issue.count < 5
        or issue.source_rev == "unknown"
        or (issue.estimated_time_lost_ms < 1000 and issue.failure_count + issue.timeout_count < 3)
    ):
        return False
    if store is not None:
        row = store.conn.execute(
            """
            SELECT state, base_sha, candidate_sha, merged_sha, release_rev
            FROM candidates
            WHERE finding_id = ? AND kind = 'change'
            ORDER BY id DESC LIMIT 1
            """,
            (issue.finding_id,),
        ).fetchone()
        if row is None:
            return True
        if str(row["state"]) in ("reverted", "rolled_back"):
            return _is_newer_than_reverted(issue.source_rev, row, repo_clone=repo_clone)
        return False
    return issue.last_attempt is None


def _observed(
    store: ImprovementStore, runs: Iterable[tuple[str, str, int]], issue: RankedIssue
) -> bool:
    for host, run, generation in runs:
        if host != issue.host:
            continue
        row = store.conn.execute(
            """SELECT stages_json FROM run_observations JOIN run_summaries
               USING (host,run_id,generation)
               WHERE host=? AND run_id=? AND generation=? AND source_rev=? AND warm_class=?""",
            (host, run, generation, issue.source_rev, issue.warm_class),
        ).fetchone()
        if row and any(
            s["stage"] == issue.stage and s["flow"] == issue.flow for s in json.loads(row[0])
        ):
            return True
    return False


def _build_request_snapshot(
    issue: RankedIssue,
    *,
    request_id: str,
    base_sha: str,
    candidate_sha: str | None,
    now_utc: datetime,
) -> dict[str, Any]:
    from .loop import (
        REQUESTED_EDIT_PREFIXES,
        REQUESTED_MAX_DIFF_LINES,
        REQUESTED_MAX_FILES,
    )

    issue_dict = issue.to_dict()
    created_at = _format_utc(now_utc)
    expires_at = _format_utc(now_utc + timedelta(hours=REQUEST_EXPIRY_HOURS))
    return {
        "v": 1,
        "format": "deskagent.improvement.request.v1",
        "request_id": request_id,
        "status": "open",
        "base_sha": base_sha,
        "candidate_sha": candidate_sha,
        "branch_name": _request_branch(request_id),
        "finding_id": issue.finding_id,
        "host": issue.host,
        "source_rev": issue.source_rev,
        "warm_class": issue.warm_class,
        "stage": issue.stage,
        "flow": issue.flow,
        "counts": {
            "count": issue.count,
            "denominator": issue.denominator,
            "timeout_count": issue.timeout_count,
            "incomplete_count": issue.incomplete_count,
            "retry_count": issue.retry_count,
            "failure_count": issue.failure_count,
        },
        "p50_ms": issue_dict["p50_ms"],
        "p95_ms": issue_dict["p95_ms"],
        "baseline_p50_ms": issue_dict["baseline_p50_ms"],
        "delta_ms": issue_dict["delta_ms"],
        "estimated_time_lost_ms": issue_dict["estimated_time_lost_ms"],
        "top_errors": issue_dict["top_errors"],
        "samples_ms": issue_dict["samples_ms"],
        "code_location": issue.code_location,
        "recommended_experiment": issue.recommended_experiment,
        "limits": {
            "allowed_prefixes": list(REQUESTED_EDIT_PREFIXES),
            "max_files": REQUESTED_MAX_FILES,
            "max_diff_lines": REQUESTED_MAX_DIFF_LINES,
            "allow_test_additions": True,
            "no_existing_test_edits": True,
        },
        "success_metric": {
            "name": f"{issue.stage}.p50_ms",
            "baseline_p50_ms": issue_dict["p50_ms"],
            "direction": "lower_is_better",
            "host": issue.host,
            "stage": issue.stage,
            "flow": issue.flow,
            "warm_class": issue.warm_class,
        },
        "created_at": created_at,
        "expires_at": expires_at,
        "attempts": 0,
        "sent_at": None,
        "finished_at": None,
        "submitted_branch": None,
        "submitted_sha": None,
        "result_summary": None,
        "reject_reason": None,
        "candidate_id": None,
        "issue": issue_dict,
    }


def expire_open_requests(state: Path, *, now: datetime | None = None) -> list[str]:
    """Persist expiry for any open request past its 24h deadline. Call under ``cycle.lock``."""
    ref_utc = _ensure_utc(now)
    directory = state / "requests"
    expired: list[str] = []
    for path, record in _iter_request_records(directory):
        if record.get("status", "open") == "open" and _is_expired(record, ref_utc):
            updated = dict(record)
            updated["status"] = "expired"
            updated["finished_at"] = _format_utc(ref_utc)
            _save_request_record(path, updated)
            expired.append(str(record["request_id"]))
    return expired


def _format_request_item(
    record: dict[str, Any],
    directory: Path,
    now_utc: datetime,
    *,
    include_notes: bool,
) -> dict[str, Any]:
    rid = str(record["request_id"])
    item: dict[str, Any] = {
        "request_id": rid,
        "status": _effective_status(record, now_utc),
        "finding_id": record.get("finding_id"),
        "stage": record.get("stage"),
        "flow": record.get("flow"),
        "host": record.get("host"),
        "source_rev": record.get("source_rev"),
        "warm_class": record.get("warm_class"),
        "code_location": record.get("code_location"),
        "base_sha": record.get("base_sha"),
        "branch_name": record.get("branch_name") or _request_branch(rid),
        "submitted_sha": record.get("submitted_sha"),
        "candidate_id": record.get("candidate_id"),
        "created_at": record.get("created_at"),
        "expires_at": record.get("expires_at"),
        "finished_at": record.get("finished_at"),
        "attempts": int(record.get("attempts") or 0),
        "sent": bool(record.get("sent_at") or (directory / f"{rid}.sent").exists()),
    }
    if include_notes:
        item["result_summary"] = record.get("result_summary")
        item["reject_reason"] = record.get("reject_reason")
    return item


def list_requests(
    state: Path,
    *,
    now: datetime | None = None,
    include_notes: bool = False,
) -> list[dict[str, Any]]:
    """Read-only listing of all request snapshots sorted newest first."""
    ref_utc = _ensure_utc(now)
    directory = state / "requests"
    items = [
        _format_request_item(record, directory, ref_utc, include_notes=include_notes)
        for _, record in _iter_request_records(directory)
    ]
    items.sort(key=lambda r: (str(r.get("created_at") or ""), str(r["request_id"])), reverse=True)
    return items


def requests_summary(
    state: Path,
    *,
    now: datetime | None = None,
    limit: int = 10,
    include_notes: bool = False,
) -> dict[str, Any]:
    """Return a sanitized summary of open and finished requests for status/digest."""
    ref_utc = _ensure_utc(now)
    day_prefix = ref_utc.strftime("%Y-%m-%d")
    items = list_requests(state, now=ref_utc, include_notes=include_notes)
    open_items = [r for r in items if r["status"] == "open"]
    finished_items = [r for r in items if r["status"] != "open"][: max(1, limit)]
    counts = {"open": 0, "submitted": 0, "rejected": 0, "expired": 0}
    created_today = 0
    for item in items:
        st = str(item["status"])
        if st in counts:
            counts[st] += 1
        if str(item.get("created_at") or "").startswith(day_prefix):
            created_today += 1
    return {
        "open": open_items,
        "finished": finished_items,
        "counts": counts,
        "created_today": created_today,
        "max_per_day": MAX_REQUESTS_PER_DAY,
        "max_open": MAX_OPEN_REQUESTS,
    }


def request_improvement(
    state: Path,
    issues: list[RankedIssue],
    *,
    base_sha: str,
    candidate_sha: str | None,
    status: str,
    store: ImprovementStore,
    fresh: set[tuple[str, str, int]],
    now: datetime,
    repo_clone: Path | None = None,
) -> str | None:
    """Called under ``cycle.lock``. Revalidate queued requests before each bounded retry."""
    ref_utc = _ensure_utc(now)
    config = state / "handoff.json"
    if not config.exists() or (state / "PAUSE_EDITS").exists() or (state / "DISABLED").exists():
        return None
    directory = ensure_private_dir(state / "requests")
    expire_open_requests(state, now=ref_utc)

    records = _iter_request_records(directory)
    open_records = [(path, rec) for path, rec in records if rec.get("status", "open") == "open"]
    entry: dict[str, Any]
    request_path: Path
    request_id: str

    if open_records:
        if len(open_records) > MAX_OPEN_REQUESTS:
            return None
        request_path, entry = open_records[0]
        request_id = str(entry["request_id"])
        if (
            entry.get("base_sha") != base_sha
            or int(entry.get("attempts") or 0) >= MAX_DELIVERY_ATTEMPTS
        ):
            return None
        if (directory / f"{request_id}.result.json").exists() or (
            directory / f"{request_id}.sent"
        ).exists():
            return None
        if entry.get("sent_at"):
            return None
        if not any(
            i.finding_id == entry.get("finding_id")
            and i.source_rev == entry.get("source_rev")
            and i.host == entry.get("host")
            and _eligible(i, entry.get("candidate_sha"), store=store, repo_clone=repo_clone)
            for i in issues
        ):
            return None
    else:
        day_prefix = ref_utc.strftime("%Y-%m-%d")
        created_today = sum(
            1 for _, rec in records if str(rec.get("created_at") or "").startswith(day_prefix)
        )
        if created_today >= MAX_REQUESTS_PER_DAY:
            return None
        if (
            status not in {"tested", "no_proposal", "deduped_or_cooling"}
            or not fresh
            or (status == "tested") != bool(candidate_sha)
        ):
            return None
        # Do not immediately re-request open, submitted, rejected or expired
        # requests for the same (finding_id, source_rev, host).
        blocked_keys = {
            (str(rec.get("finding_id")), str(rec.get("source_rev")), str(rec.get("host")))
            for _, rec in records
            if str(rec.get("status") or "open") in {"open", "submitted", "rejected", "expired"}
        }
        issue: RankedIssue | None = None
        request_id = ""
        request_path = directory
        for cand_issue in issues:
            if (cand_issue.finding_id, cand_issue.source_rev, cand_issue.host) in blocked_keys:
                continue
            if not _eligible(cand_issue, candidate_sha, store=store, repo_clone=repo_clone):
                continue
            if not _observed(store, fresh, cand_issue):
                continue
            cand_rid = hashlib.sha256(
                f"{base_sha}:{cand_issue.finding_id}:{cand_issue.source_rev}:{cand_issue.host}".encode()
            ).hexdigest()[:24]
            cand_path = directory / f"{cand_rid}.json"
            if cand_path.exists():
                continue
            issue = cand_issue
            request_id = cand_rid
            request_path = cand_path
            break
        if not issue:
            return None
        entry = _build_request_snapshot(
            issue,
            request_id=request_id,
            base_sha=base_sha,
            candidate_sha=candidate_sha,
            now_utc=ref_utc,
        )

    entry = dict(entry)
    entry["attempts"] = int(entry.get("attempts") or 0) + 1
    _save_request_record(request_path, entry)
    if _post(config, request_id):
        sent_iso = _format_utc(ref_utc)
        entry["sent_at"] = sent_iso
        _save_request_record(request_path, entry)
        atomic_write_private(directory / f"{request_id}.sent", sent_iso.encode("utf-8"))
        return "improvement_request_sent"
    return "improvement_request_deferred"


def submit_result(
    state_dir: Path,
    store: ImprovementStore,
    *,
    request_id: str,
    branch: str,
    sha: str,
    summary: str,
    repo_clone: Path | None = None,
    remote_name: str = "origin",
    remote_branch: str = "main",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate and enqueue an agent-submitted branch for an open code request."""
    from .loop import (
        REQUESTED_EDIT_PREFIXES,
        REQUESTED_MAX_DIFF_LINES,
        REQUESTED_MAX_FILES,
        cycle_lock,
    )
    from .publish import (
        _commit_exists,
        _ensure_commit_present,
        _fetch_remote_branch,
        _git,
        _is_ancestor,
        _is_safe_branch_name,
        _resolve_remote_ref,
        enqueue_candidate,
    )

    ref_utc = _ensure_utc(now)
    rid = request_id.strip().lower()
    if _REQUEST_ID_RE.fullmatch(rid) is None:
        return {
            "ok": False,
            "error": "invalid_request_id",
            "message": "Request ID must be 24 lowercase hex chars.",
        }
    cand_sha = sha.strip().lower()
    if _HEX_SHA_RE.fullmatch(cand_sha) is None:
        return {
            "ok": False,
            "error": "invalid_sha",
            "message": "Commit SHA must be 40 lowercase hex chars.",
        }
    expected_branch = _request_branch(rid)
    if branch != expected_branch or not _is_safe_branch_name(branch):
        return {
            "ok": False,
            "error": "invalid_branch",
            "message": f"Branch must be exactly {expected_branch}.",
        }
    try:
        safe_summary = sanitize_agent_text(summary)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_summary", "message": str(exc)}

    lock_path = state_dir / "cycle.lock"
    with cycle_lock(lock_path) as acquired:
        if not acquired:
            return {
                "ok": False,
                "error": "cycle_locked",
                "message": "Another improvement cycle holds cycle.lock; retry shortly.",
            }

        expire_open_requests(state_dir, now=ref_utc)
        directory = state_dir / "requests"
        request_path = directory / f"{rid}.json"
        if not request_path.exists():
            return {
                "ok": False,
                "error": "unknown_request_id",
                "message": f"No request found for id {rid}.",
            }
        entry = _read_request_file(request_path)
        if entry is None:
            return {
                "ok": False,
                "error": "unreadable_request",
                "message": f"Request record {rid} is unreadable or invalid.",
            }

        cur_status = _effective_status(entry, ref_utc)
        if cur_status == "submitted":
            if entry.get("submitted_sha") == cand_sha and entry.get("submitted_branch") == branch:
                return {
                    "ok": True,
                    "status": "submitted",
                    "already_submitted": True,
                    "request_id": rid,
                    "branch": branch,
                    "sha": cand_sha,
                    "candidate_id": entry.get("candidate_id"),
                }
            return {
                "ok": False,
                "error": "request_already_submitted",
                "message": f"Request {rid} was already submitted with a different result.",
            }
        if cur_status != "open":
            return {
                "ok": False,
                "error": f"request_{cur_status}",
                "message": f"Request {rid} is not open (status={cur_status}).",
            }

        clone = repo_clone if repo_clone is not None else (state_dir / "repo")
        if not (clone / ".git").exists():
            return {
                "ok": False,
                "error": "repo_clone_missing",
                "message": "Repository clone is missing; pass --repo-clone.",
            }

        ok_main, main_sha = _fetch_remote_branch(clone, remote_name, remote_branch)
        if not ok_main or main_sha is None:
            return {
                "ok": False,
                "error": "remote_main_unavailable",
                "message": f"Could not fetch {remote_name}/{remote_branch}.",
            }

        ok_ls, remote_sha = _resolve_remote_ref(clone, remote_name, branch)
        if not ok_ls:
            return {
                "ok": False,
                "error": "remote_check_failed",
                "message": f"Could not query {remote_name}/{branch}.",
            }
        if remote_sha is None:
            return {
                "ok": False,
                "error": "branch_missing_on_origin",
                "message": f"Branch {branch} does not exist on {remote_name}.",
            }
        if remote_sha != cand_sha:
            return {
                "ok": False,
                "error": "branch_sha_mismatch",
                "message": f"Branch {branch} on {remote_name} is at {remote_sha}, not {cand_sha}.",
            }

        if not _ensure_commit_present(clone, remote_name, branch, cand_sha):
            return {
                "ok": False,
                "error": "commit_unavailable",
                "message": f"Commit {cand_sha} could not be fetched from {remote_name}/{branch}.",
            }

        req_base = str(entry.get("base_sha") or "").strip().lower()
        if cand_sha == main_sha or _is_ancestor(clone, cand_sha, main_sha):
            return {
                "ok": False,
                "error": "commit_already_in_main",
                "message": f"Commit {cand_sha} is already in {remote_name}/{remote_branch}.",
            }
        if req_base and cand_sha == req_base:
            return {
                "ok": False,
                "error": "empty_submission",
                "message": f"Commit {cand_sha} equals request base_sha.",
            }
        if _is_ancestor(clone, main_sha, cand_sha):
            effective_base = main_sha
        elif (
            req_base
            and _HEX_REV_RE.fullmatch(req_base)
            and _commit_exists(clone, req_base)
            and _is_ancestor(clone, req_base, cand_sha)
        ):
            effective_base = req_base
        else:
            return {
                "ok": False,
                "error": "branch_not_based_on_main",
                "message": f"Commit {cand_sha} does not build on {remote_name}/{remote_branch} or request base.",
            }

        parents_proc = _git(clone, "rev-list", "--parents", "-n", "1", cand_sha)
        p_tokens = parents_proc.stdout.strip().split()
        if parents_proc.returncode != 0 or not p_tokens or p_tokens[0] != cand_sha:
            return {
                "ok": False,
                "error": "commit_unavailable",
                "message": f"Could not inspect parents of commit {cand_sha}.",
            }
        if len(p_tokens) != 2:
            return {
                "ok": False,
                "error": "non_linear_commit",
                "message": (
                    "Submitted branch must be a single non-merge commit on top of "
                    f"{remote_name}/{remote_branch} or request base."
                ),
            }
        if p_tokens[1] != effective_base:
            return {
                "ok": False,
                "error": "multiple_commits",
                "message": (
                    "Submitted branch must contain exactly one commit on top of "
                    f"{remote_name}/{remote_branch} or request base; squash before submitting."
                ),
            }

        success_metric = entry.get("success_metric") or {}
        metric_name = (
            str(success_metric["name"])
            if isinstance(success_metric, dict) and success_metric.get("name")
            else f"{entry.get('stage') or 'action'}.p50_ms"
        )
        raw_p50 = entry.get("p50_ms")
        baseline_p50 = float(raw_p50) if isinstance(raw_p50, (int, float)) else None
        cand_id = enqueue_candidate(
            store,
            finding_id=str(entry["finding_id"]),
            base_sha=effective_base,
            candidate_sha=cand_sha,
            branch_name=branch,
            allowed_prefixes=REQUESTED_EDIT_PREFIXES,
            max_files=REQUESTED_MAX_FILES,
            max_diff_lines=REQUESTED_MAX_DIFF_LINES,
            requested_code=True,
            baseline_host=str(entry["host"]) if entry.get("host") else None,
            baseline_stage=str(entry["stage"]) if entry.get("stage") else None,
            baseline_flow=str(entry["flow"]) if entry.get("flow") else None,
            baseline_warm_class=str(entry["warm_class"]) if entry.get("warm_class") else None,
            baseline_live_p50_ms=baseline_p50,
            metric_name=metric_name,
            baseline_value=baseline_p50,
            notes=f"req-{rid[:8]}",
        )

        updated = dict(entry)
        updated["status"] = "submitted"
        updated["finished_at"] = _format_utc(ref_utc)
        updated["submitted_branch"] = branch
        updated["submitted_sha"] = cand_sha
        updated["result_summary"] = safe_summary
        updated["candidate_id"] = cand_id
        _save_request_record(request_path, updated)
        return {
            "ok": True,
            "status": "submitted",
            "already_submitted": False,
            "request_id": rid,
            "branch": branch,
            "sha": cand_sha,
            "base_sha": effective_base,
            "candidate_id": cand_id,
            "rebase_needed": effective_base != main_sha,
        }


def reject_request(
    state_dir: Path,
    *,
    request_id: str,
    reason: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Reject an open code request with a sanitized one-line reason."""
    from .loop import cycle_lock

    ref_utc = _ensure_utc(now)
    rid = request_id.strip().lower()
    if _REQUEST_ID_RE.fullmatch(rid) is None:
        return {
            "ok": False,
            "error": "invalid_request_id",
            "message": "Request ID must be 24 lowercase hex chars.",
        }
    try:
        safe_reason = sanitize_agent_text(reason)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_reason", "message": str(exc)}

    lock_path = state_dir / "cycle.lock"
    with cycle_lock(lock_path) as acquired:
        if not acquired:
            return {
                "ok": False,
                "error": "cycle_locked",
                "message": "Another improvement cycle holds cycle.lock; retry shortly.",
            }

        expire_open_requests(state_dir, now=ref_utc)
        directory = state_dir / "requests"
        request_path = directory / f"{rid}.json"
        if not request_path.exists():
            return {
                "ok": False,
                "error": "unknown_request_id",
                "message": f"No request found for id {rid}.",
            }
        entry = _read_request_file(request_path)
        if entry is None:
            return {
                "ok": False,
                "error": "unreadable_request",
                "message": f"Request record {rid} is unreadable or invalid.",
            }

        cur_status = _effective_status(entry, ref_utc)
        if cur_status != "open":
            return {
                "ok": False,
                "error": f"request_{cur_status}",
                "message": f"Request {rid} is not open (status={cur_status}).",
            }

        updated = dict(entry)
        updated["status"] = "rejected"
        updated["finished_at"] = _format_utc(ref_utc)
        updated["reject_reason"] = safe_reason
        _save_request_record(request_path, updated)
        return {
            "ok": True,
            "status": "rejected",
            "request_id": rid,
        }
