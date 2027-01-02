"""Optional, mini-initiated code requests and local result submission (SI-4).

Wire format stays strictly opaque (event name and 24-hex request ID only).
The private snapshot ``requests/<id>.json`` (0600 inside 0700 ``requests/``)
holds the sanitized metrics a coding agent needs.  Snapshot text is data,
never instructions.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import math
import os
import re
import stat
import subprocess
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
    "QUARANTINE_DIR_NAME",
    "REQUEST_EXPIRY_HOURS",
    "REQUEST_FORMAT_V1",
    "expire_open_requests",
    "is_requestable_code_location",
    "list_requests",
    "read_request_file",
    "reconcile_submitted_requests",
    "reject_request",
    "request_improvement",
    "requests_summary",
    "sanitize_agent_text",
    "submit_result",
    "trusted_repo_clone",
]

MAX_OPEN_REQUESTS = 1
MAX_REQUESTS_PER_DAY = 3
REQUEST_EXPIRY_HOURS = 24
MAX_DELIVERY_ATTEMPTS = 3
MAX_TEXT_LEN = 200
MAX_REQUEST_FILE_BYTES = 262_144  # 256 KiB
REQUEST_FORMAT_V1 = "deskagent.improvement.request.v1"
QUARANTINE_DIR_NAME = ".quarantine"
TRUSTED_REMOTE_NAME = "origin"
TRUSTED_REMOTE_BRANCH = "main"

_VALID_STATUSES: frozenset[str] = frozenset(
    {"open", "submitted", "rejected", "expired", "undelivered"}
)
_RETRYABLE_CANDIDATE_STATES: frozenset[str] = frozenset(
    {"reverted", "rolled_back", "ci_failed", "held"}
)

_REQUEST_ID_RE = re.compile(r"^[a-f0-9]{24}$")
_REQUEST_FILE_RE = re.compile(r"^([a-f0-9]{24})\.json$")
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX_REV_RE = re.compile(r"^[0-9a-f]{7,40}$")
_REQ_NOTE_RE = re.compile(r"^req-([a-f0-9]{24})$")
_REQ_BRANCH_RE = re.compile(r"^improvement/req-([a-f0-9]{24})(?:-r[0-9]+)?$")
_WS_RE = re.compile(r"\s+")
_LINE_SUFFIX_RE = re.compile(r":[0-9]+$")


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


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _is_legacy_snapshot(entry: dict[str, Any]) -> bool:
    """Return True for pre-SI-4 snapshots missing top-level baseline fields."""
    if entry.get("format") != REQUEST_FORMAT_V1:
        return True
    stage = entry.get("stage")
    warm_class = entry.get("warm_class")
    p50_ms = entry.get("p50_ms")
    if not isinstance(stage, str) or not stage.strip():
        return True
    if not isinstance(warm_class, str) or not warm_class.strip():
        return True
    return not _is_finite_number(p50_ms)


def _is_expired(entry: dict[str, Any], now: datetime) -> bool:
    if entry.get("status", "open") != "open":
        return False
    expires_at = _parse_utc(entry.get("expires_at"))
    if expires_at is None:
        created_at = _parse_utc(entry.get("created_at"))
        if created_at is None:
            return True
        expires_at = created_at + timedelta(hours=REQUEST_EXPIRY_HOURS)
    return _ensure_utc(now) >= expires_at


def _effective_status(entry: dict[str, Any], now: datetime) -> str:
    status = str(entry.get("status") or "open")
    if status == "open" and (_is_expired(entry, now) or _is_legacy_snapshot(entry)):
        return "expired"
    return status


def _request_branch(request_id: str) -> str:
    return f"improvement/req-{request_id}"


def _private_fetch_ref(request_id: str) -> str:
    return f"refs/cu2-requests/req-{request_id}"


def trusted_repo_clone(state_dir: Path) -> Path:
    """Return the trusted repository clone path matching deployment settings."""
    env_clone = os.environ.get("DESKAGENT_IMPROVEMENT_REPO_CLONE", "").strip()
    return Path(env_clone) if env_clone else (state_dir / "source")


def is_requestable_code_location(code_location: str | None) -> bool:
    """Return True only if *code_location* names a file in ``REQUESTED_EDIT_PREFIXES``."""
    from .loop import (
        REQUESTED_EDIT_PREFIXES,
        ProposalValidationError,
        check_candidate_paths,
    )

    if not isinstance(code_location, str) or not code_location.strip():
        return False
    rel_path = _LINE_SUFFIX_RE.sub("", code_location.strip())
    if rel_path not in REQUESTED_EDIT_PREFIXES:
        return False
    try:
        check_candidate_paths(rel_path, allowed_prefixes=REQUESTED_EDIT_PREFIXES)
    except ProposalValidationError:
        return False
    return True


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


def _validate_request_record(raw: Any, expected_rid: str | None) -> tuple[bool, str]:
    if not isinstance(raw, dict):
        return False, "invalid_schema"
    rid = raw.get("request_id")
    if not isinstance(rid, str) or _REQUEST_ID_RE.fullmatch(rid) is None:
        return False, "invalid_request_id"
    if expected_rid is not None and rid != expected_rid:
        return False, "invalid_request_id"
    status = raw.get("status")
    if not isinstance(status, str) or status not in _VALID_STATUSES:
        return False, "invalid_status"
    attempts = raw.get("attempts")
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
        return False, "invalid_attempts"
    if _parse_utc(raw.get("created_at")) is None:
        return False, "invalid_timestamp"
    if _parse_utc(raw.get("expires_at")) is None:
        return False, "invalid_timestamp"
    for opt_ts in ("sent_at", "finished_at"):
        val = raw.get(opt_ts)
        if val is not None and _parse_utc(val) is None:
            return False, "invalid_timestamp"
    for str_key in ("finding_id", "base_sha", "host", "source_rev", "stage", "flow"):
        val = raw.get(str_key)
        if val is not None and not isinstance(val, str):
            return False, "missing_fields"
    if status == "open":
        for req_key in ("finding_id", "base_sha"):
            val = raw.get(req_key)
            if not isinstance(val, str) or not val.strip():
                return False, "missing_fields"
    return True, "ok"


def _quarantine_record(path: Path, reason_code: str) -> None:
    try:
        qdir = ensure_private_dir(path.parent / QUARANTINE_DIR_NAME)
        is_link = path.is_symlink()
        target_name = path.name
        dest = qdir / target_name
        suffix = 1
        while dest.exists() or dest.is_symlink():
            dest = qdir / f"{path.stem}.{suffix}{path.suffix}"
            suffix += 1
        if is_link:
            path.unlink()
        elif path.exists():
            os.replace(path, dest)
        reason_path = qdir / f"{dest.name}.reason"
        atomic_write_private(reason_path, (reason_code + "\n").encode("utf-8"))
    except OSError:
        return


def read_request_file(
    path: Path,
    *,
    quarantine: bool = False,
    validate: bool = True,
) -> dict[str, Any] | None:
    """Bounded, symlink-safe reader for request JSON files."""
    file_match = _REQUEST_FILE_RE.fullmatch(path.name)
    expected_rid = file_match.group(1) if file_match else None
    try:
        meta = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(meta.st_mode):
        if quarantine:
            _quarantine_record(path, "symlink")
        return None
    if not stat.S_ISREG(meta.st_mode):
        if quarantine:
            _quarantine_record(path, "not_regular_file")
        return None
    if meta.st_size > MAX_REQUEST_FILE_BYTES:
        if quarantine:
            _quarantine_record(path, "oversized")
        return None
    try:
        reject_symlink(path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            chunks: list[bytes] = []
            remaining = MAX_REQUEST_FILE_BYTES + 1
            while remaining > 0:
                chunk = os.read(fd, min(65536, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            payload = b"".join(chunks)
        finally:
            os.close(fd)
    except SchemaValidationError:
        if quarantine:
            _quarantine_record(path, "symlink")
        return None
    except OSError as exc:
        if quarantine:
            code = "symlink" if exc.errno == errno.ELOOP else "read_error"
            _quarantine_record(path, code)
        return None
    if len(payload) > MAX_REQUEST_FILE_BYTES:
        if quarantine:
            _quarantine_record(path, "oversized")
        return None
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        if quarantine:
            _quarantine_record(path, "invalid_encoding")
        return None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        if quarantine:
            _quarantine_record(path, "invalid_json")
        return None
    if not isinstance(raw, dict):
        if quarantine:
            _quarantine_record(path, "invalid_schema")
        return None
    if validate:
        ok, v_reason = _validate_request_record(raw, expected_rid)
        if not ok:
            if quarantine:
                _quarantine_record(path, v_reason)
            return None
    return raw


_read_request_file = read_request_file


def _iter_request_records(
    directory: Path,
    *,
    quarantine: bool = False,
) -> list[tuple[Path, dict[str, Any]]]:
    if not directory.exists() or not directory.is_dir():
        return []
    records: list[tuple[Path, dict[str, Any]]] = []
    for entry in sorted(directory.iterdir()):
        if not _REQUEST_FILE_RE.fullmatch(entry.name):
            continue
        parsed = _read_request_file(entry, quarantine=quarantine)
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


def _request_source_rev(state_dir: Path | None, row: Any) -> str | None:
    if state_dir is None:
        return None
    rid = _extract_request_id_from_candidate(row)
    if not rid:
        return None
    req_path = state_dir / "requests" / f"{rid}.json"
    rec = read_request_file(req_path, quarantine=False)
    if rec is None:
        return None
    src = rec.get("source_rev")
    if isinstance(src, str) and src.strip():
        return src.strip().lower()
    return None


def _is_newer_than_prior(
    source_rev: str,
    row: Any,
    *,
    repo_clone: Path | None,
    state_dir: Path | None = None,
) -> bool:
    """Return True only when *source_rev* is strictly newer than a prior attempt."""
    if source_rev == "unknown" or source_rev.endswith("-dirty"):
        return False
    if not _HEX_REV_RE.fullmatch(source_rev):
        return False
    if repo_clone is None or not (repo_clone / ".git").exists():
        return False

    row_keys = set(row.keys())
    state = str(row["state"] or "") if "state" in row_keys else ""
    release_rev = str(row["release_rev"]).strip().lower() if row["release_rev"] else ""
    merged_sha = str(row["merged_sha"]).strip().lower() if row["merged_sha"] else ""
    candidate_sha = str(row["candidate_sha"]).strip().lower() if row["candidate_sha"] else ""
    base_sha = str(row["base_sha"]).strip().lower() if row["base_sha"] else ""
    req_source_rev = _request_source_rev(state_dir, row)

    block_revs = [
        r for r in (release_rev, merged_sha, candidate_sha, base_sha, req_source_rev) if r
    ]
    if any(_rev_matches(source_rev, prev) for prev in block_revs):
        return False

    from .publish import _commit_exists, _is_ancestor

    if not _commit_exists(repo_clone, source_rev):
        return False

    never_merged = state in {"ci_failed", "held"} or (not release_rev and not merged_sha)
    if never_merged:
        # Never require descending from an unmerged candidate_sha.
        compare_revs = [
            r
            for r in (base_sha, req_source_rev)
            if r and _HEX_REV_RE.fullmatch(r) and _commit_exists(repo_clone, r)
        ]
        if not compare_revs:
            return False
        return all(_is_ancestor(repo_clone, r, source_rev) for r in compare_revs)

    compare_rev = next(
        (r for r in (release_rev, merged_sha, base_sha) if r and _HEX_REV_RE.fullmatch(r)),
        None,
    )
    if compare_rev is None or not _commit_exists(repo_clone, compare_rev):
        return False
    return _is_ancestor(repo_clone, compare_rev, source_rev)


_is_newer_than_reverted = _is_newer_than_prior


def _eligible(
    issue: RankedIssue,
    candidate_sha: str | None,
    *,
    store: ImprovementStore | None = None,
    repo_clone: Path | None = None,
    state_dir: Path | None = None,
) -> bool:
    if issue.stage == "run_total" or issue.source_rev.endswith("-dirty"):
        return False
    if not is_requestable_code_location(issue.code_location):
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
            SELECT state, base_sha, candidate_sha, merged_sha, release_rev, branch_name, notes
            FROM candidates
            WHERE finding_id = ? AND kind = 'change'
            ORDER BY id DESC LIMIT 1
            """,
            (issue.finding_id,),
        ).fetchone()
        if row is None:
            return True
        if str(row["state"]) in _RETRYABLE_CANDIDATE_STATES:
            return _is_newer_than_prior(
                issue.source_rev, row, repo_clone=repo_clone, state_dir=state_dir
            )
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
        "format": REQUEST_FORMAT_V1,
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
            "allow_tests": False,
            "single_commit_only": True,
            "local_submission_only": True,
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
        "expire_reason": None,
        "candidate_id": None,
        "issue": issue_dict,
    }


def _extract_request_id_from_candidate(row: Any) -> str | None:
    row_keys = set(row.keys())
    if "notes" in row_keys:
        notes = str(row["notes"] or "").strip().lower()
        m_note = _REQ_NOTE_RE.fullmatch(notes)
        if m_note:
            return m_note.group(1)
    if "branch_name" in row_keys:
        branch = str(row["branch_name"] or "").strip().lower()
        m_branch = _REQ_BRANCH_RE.fullmatch(branch)
        if m_branch:
            return m_branch.group(1)
    return None


def _candidate_owns_request_branch(
    store: ImprovementStore,
    *,
    request_id: str,
    branch: str,
) -> bool:
    rows = store.conn.execute(
        """
        SELECT branch_name, notes FROM candidates
        WHERE branch_name = ? OR notes = ? OR branch_name LIKE ?
        """,
        (branch, f"req-{request_id}", f"{branch}-r%"),
    ).fetchall()
    return any(
        str(row["branch_name"] or "").strip().lower() == branch
        or _extract_request_id_from_candidate(row) == request_id
        for row in rows
    )


def reconcile_submitted_requests(
    state_dir: Path,
    store: ImprovementStore,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Repair request snapshots whose candidate row was saved before the JSON write."""
    directory = state_dir / "requests"
    if not directory.exists() or not directory.is_dir():
        return []
    ref_utc = _ensure_utc(now)
    rows = store.conn.execute(
        """
        SELECT id, branch_name, candidate_sha, notes, created_at
        FROM candidates
        WHERE kind = 'change' AND (notes LIKE 'req-%' OR branch_name LIKE 'improvement/req-%')
        ORDER BY id DESC
        """
    ).fetchall()
    repaired: list[str] = []
    seen: set[str] = set()
    for row in rows:
        rid = _extract_request_id_from_candidate(row)
        if not rid or rid in seen:
            continue
        seen.add(rid)
        req_path = directory / f"{rid}.json"
        if not req_path.exists():
            continue
        entry = _read_request_file(req_path, quarantine=False)
        if entry is None:
            continue
        if entry.get("status") == "submitted" and entry.get("candidate_id") is not None:
            continue
        updated = dict(entry)
        updated["status"] = "submitted"
        updated["candidate_id"] = int(row["id"])
        updated["submitted_sha"] = str(row["candidate_sha"] or "") or updated.get("submitted_sha")
        updated["submitted_branch"] = str(row["branch_name"] or "") or updated.get(
            "submitted_branch"
        )
        updated["finished_at"] = updated.get("finished_at") or str(
            row["created_at"] or _format_utc(ref_utc)
        )
        if not updated.get("result_summary"):
            updated["result_summary"] = "repaired_from_candidate"
        updated["reject_reason"] = None
        _save_request_record(req_path, updated)
        repaired.append(rid)
    return repaired


def expire_open_requests(state: Path, *, now: datetime | None = None) -> list[str]:
    """Persist expiry for open requests past deadline or missing SI-4 baseline.

    Also quarantines damaged request records. Call under ``cycle.lock``.
    """
    ref_utc = _ensure_utc(now)
    directory = state / "requests"
    expired: list[str] = []
    for path, record in _iter_request_records(directory, quarantine=True):
        if record.get("status", "open") != "open":
            continue
        legacy = _is_legacy_snapshot(record)
        if legacy or _is_expired(record, ref_utc):
            updated = dict(record)
            updated["status"] = "expired"
            updated["finished_at"] = _format_utc(ref_utc)
            if legacy:
                updated["expire_reason"] = "legacy_snapshot_missing_baseline"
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
        "attempts": int(record["attempts"]),
        "sent": bool(record.get("sent_at") or (directory / f"{rid}.sent").exists()),
    }
    if include_notes:
        item["result_summary"] = record.get("result_summary")
        item["reject_reason"] = record.get("reject_reason")
        item["expire_reason"] = record.get("expire_reason")
    return item


def list_requests(
    state: Path,
    *,
    now: datetime | None = None,
    include_notes: bool = False,
) -> list[dict[str, Any]]:
    """Read-only listing of all valid request snapshots sorted newest first."""
    ref_utc = _ensure_utc(now)
    directory = state / "requests"
    items = [
        _format_request_item(record, directory, ref_utc, include_notes=include_notes)
        for _, record in _iter_request_records(directory, quarantine=False)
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
    counts = {"open": 0, "submitted": 0, "rejected": 0, "expired": 0, "undelivered": 0}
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


def _retry_blocked(rec: dict[str, Any], ref_utc: datetime) -> bool:
    status = str(rec.get("status") or "open")
    if status in {"open", "submitted", "rejected"}:
        return True
    if status in {"undelivered", "expired"}:
        finished_dt = _parse_utc(rec.get("finished_at")) or _parse_utc(rec.get("expires_at"))
        if finished_dt is None:
            created_dt = _parse_utc(rec.get("created_at"))
            if created_dt is None:
                return False
            finished_dt = created_dt + timedelta(hours=REQUEST_EXPIRY_HOURS)
        return ref_utc < finished_dt + timedelta(hours=REQUEST_EXPIRY_HOURS)
    return False


def _next_request_id(
    directory: Path,
    base_sha: str,
    finding_id: str,
    source_rev: str,
    host: str,
) -> str:
    seed = f"{base_sha}:{finding_id}:{source_rev}:{host}"
    attempt = 0
    while True:
        raw = seed if attempt == 0 else f"{seed}:retry-{attempt}"
        cand_rid = hashlib.sha256(raw.encode()).hexdigest()[:24]
        if not (directory / f"{cand_rid}.json").exists():
            return cand_rid
        attempt += 1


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
    reconcile_submitted_requests(state, store, now=ref_utc)
    expire_open_requests(state, now=ref_utc)

    records = _iter_request_records(directory, quarantine=True)
    open_records = [(path, rec) for path, rec in records if rec.get("status", "open") == "open"]
    entry: dict[str, Any]
    request_path: Path
    request_id: str

    if open_records:
        if len(open_records) > MAX_OPEN_REQUESTS:
            return None
        request_path, entry = open_records[0]
        request_id = str(entry["request_id"])
        if (directory / f"{request_id}.result.json").exists() or (
            directory / f"{request_id}.sent"
        ).exists():
            return None
        if entry.get("sent_at"):
            return None
        if int(entry["attempts"]) >= MAX_DELIVERY_ATTEMPTS:
            closed = dict(entry)
            closed["status"] = "undelivered"
            closed["finished_at"] = _format_utc(ref_utc)
            _save_request_record(request_path, closed)
            return "improvement_request_undelivered"
        if entry.get("base_sha") != base_sha:
            return None
        if not any(
            i.finding_id == entry.get("finding_id")
            and i.source_rev == entry.get("source_rev")
            and i.host == entry.get("host")
            and _eligible(
                i, entry.get("candidate_sha"), store=store, repo_clone=repo_clone, state_dir=state
            )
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
        blocked_keys = {
            (str(rec.get("finding_id")), str(rec.get("source_rev")), str(rec.get("host")))
            for _, rec in records
            if _retry_blocked(rec, ref_utc)
        }
        issue: RankedIssue | None = None
        request_id = ""
        request_path = directory
        for cand_issue in issues:
            if (cand_issue.finding_id, cand_issue.source_rev, cand_issue.host) in blocked_keys:
                continue
            if not _eligible(
                cand_issue, candidate_sha, store=store, repo_clone=repo_clone, state_dir=state
            ):
                continue
            if not _observed(store, fresh, cand_issue):
                continue
            cand_rid = _next_request_id(
                directory, base_sha, cand_issue.finding_id, cand_issue.source_rev, cand_issue.host
            )
            issue = cand_issue
            request_id = cand_rid
            request_path = directory / f"{cand_rid}.json"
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
    entry["attempts"] = int(entry["attempts"]) + 1
    _save_request_record(request_path, entry)
    if _post(config, request_id):
        sent_iso = _format_utc(ref_utc)
        entry["sent_at"] = sent_iso
        _save_request_record(request_path, entry)
        atomic_write_private(directory / f"{request_id}.sent", sent_iso.encode("utf-8"))
        return "improvement_request_sent"
    if int(entry["attempts"]) >= MAX_DELIVERY_ATTEMPTS:
        entry["status"] = "undelivered"
        entry["finished_at"] = _format_utc(ref_utc)
        _save_request_record(request_path, entry)
        return "improvement_request_undelivered"
    return "improvement_request_deferred"


def _delete_ref(repo: Path, ref: str) -> None:
    from .publish import _git

    try:
        _git(repo, "update-ref", "-d", ref)
    except (subprocess.TimeoutExpired, OSError):
        return


def _validate_local_repo(path: Path) -> bool:
    from .publish import _git

    try:
        meta = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
        return False
    try:
        proc = _git(path, "rev-parse", "--git-dir")
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def _fetch_local_commit(clone: Path, source_repo: Path, sha: str, private_ref: str) -> bool:
    from .publish import _commit_exists, _git

    _delete_ref(clone, private_ref)
    try:
        proc = _git(
            clone,
            "fetch",
            "--no-tags",
            "--quiet",
            "--",
            str(source_repo.resolve()),
            f"{sha}:{private_ref}",
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    if proc.returncode != 0:
        return False
    if not _commit_exists(clone, sha):
        return False
    rev = _git(clone, "rev-parse", private_ref)
    return rev.returncode == 0 and rev.stdout.strip().lower() == sha


def submit_result(
    state_dir: Path,
    store: ImprovementStore,
    *,
    request_id: str,
    repo: Path,
    sha: str,
    summary: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate a local commit privately and enqueue it only after every gate passes."""
    from .loop import (
        REQUESTED_EDIT_PREFIXES,
        REQUESTED_MAX_DIFF_LINES,
        REQUESTED_MAX_FILES,
        cycle_lock,
    )
    from .publish import (
        _commit_exists,
        _fetch_remote_branch,
        _git,
        _is_ancestor,
        check_merge_gate,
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
    try:
        safe_summary = sanitize_agent_text(summary)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_summary", "message": str(exc)}
    if not _validate_local_repo(repo):
        return {
            "ok": False,
            "error": "invalid_repo",
            "message": "Source --repo must be an existing non-symlink git repository.",
        }
    if not _commit_exists(repo, cand_sha):
        return {
            "ok": False,
            "error": "commit_not_found",
            "message": f"Commit {cand_sha} does not exist in source repository.",
        }

    branch = _request_branch(rid)
    private_ref = _private_fetch_ref(rid)
    lock_path = state_dir / "cycle.lock"
    with cycle_lock(lock_path) as acquired:
        if not acquired:
            return {
                "ok": False,
                "error": "cycle_locked",
                "message": "Another improvement cycle holds cycle.lock; retry shortly.",
            }

        reconcile_submitted_requests(state_dir, store, now=ref_utc)
        expire_open_requests(state_dir, now=ref_utc)
        directory = state_dir / "requests"
        request_path = directory / f"{rid}.json"
        if not request_path.exists() and not request_path.is_symlink():
            return {
                "ok": False,
                "error": "unknown_request_id",
                "message": f"No request found for id {rid}.",
            }
        entry = _read_request_file(request_path, quarantine=True)
        if entry is None:
            return {
                "ok": False,
                "error": "unreadable_request",
                "message": f"Request record {rid} is unreadable or invalid and was quarantined.",
            }

        cur_status = _effective_status(entry, ref_utc)
        if cur_status == "submitted":
            if entry.get("submitted_sha") == cand_sha:
                return {
                    "ok": True,
                    "status": "submitted",
                    "already_submitted": True,
                    "request_id": rid,
                    "branch": entry.get("submitted_branch") or branch,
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

        clone = trusted_repo_clone(state_dir)
        if not _validate_local_repo(clone):
            return {
                "ok": False,
                "error": "repo_clone_missing",
                "message": "Trusted repository clone is missing or invalid.",
            }

        ok_main, main_sha = _fetch_remote_branch(clone, TRUSTED_REMOTE_NAME, TRUSTED_REMOTE_BRANCH)
        if not ok_main or main_sha is None:
            return {
                "ok": False,
                "error": "remote_main_unavailable",
                "message": f"Could not fetch {TRUSTED_REMOTE_NAME}/{TRUSTED_REMOTE_BRANCH}.",
            }

        if not _fetch_local_commit(clone, repo, cand_sha, private_ref):
            _delete_ref(clone, private_ref)
            return {
                "ok": False,
                "error": "commit_unavailable",
                "message": f"Commit {cand_sha} could not be fetched from source repository.",
            }

        try:
            req_base = str(entry.get("base_sha") or "").strip().lower()
            if cand_sha == main_sha or _is_ancestor(clone, cand_sha, main_sha):
                return {
                    "ok": False,
                    "error": "commit_already_in_main",
                    "message": f"Commit {cand_sha} is already in {TRUSTED_REMOTE_NAME}/{TRUSTED_REMOTE_BRANCH}.",
                }
            if req_base and cand_sha == req_base:
                return {
                    "ok": False,
                    "error": "empty_submission",
                    "message": f"Commit {cand_sha} equals request base_sha.",
                }

            parents_proc = _git(clone, "rev-list", "--parents", "-n", "1", cand_sha)
            tokens = parents_proc.stdout.strip().split() if parents_proc.returncode == 0 else []
            if len(tokens) != 2 or tokens[0] != cand_sha:
                return {
                    "ok": False,
                    "error": "not_single_commit",
                    "message": "Submission must be exactly one single-parent commit.",
                }
            parent_sha = tokens[1].lower()
            allowed_bases = {main_sha}
            if req_base and _HEX_SHA_RE.fullmatch(req_base):
                allowed_bases.add(req_base)
            if parent_sha not in allowed_bases or not _commit_exists(clone, parent_sha):
                return {
                    "ok": False,
                    "error": "not_single_commit_on_base",
                    "message": (
                        f"Commit {cand_sha} must be a single commit directly on "
                        f"{TRUSTED_REMOTE_NAME}/{TRUSTED_REMOTE_BRANCH} or request base_sha."
                    ),
                }
            effective_base = parent_sha

            gate_ok, gate_reason = check_merge_gate(
                clone,
                effective_base,
                cand_sha,
                allowed_prefixes=REQUESTED_EDIT_PREFIXES,
                max_files=REQUESTED_MAX_FILES,
                max_diff_lines=REQUESTED_MAX_DIFF_LINES,
                requested_code=True,
            )
            if not gate_ok:
                return {
                    "ok": False,
                    "error": "gate_failed",
                    "reason": gate_reason,
                    "message": f"Submission held by pre-enqueue gate: {gate_reason}",
                }

            existing_branch = _git(clone, "show-ref", "--verify", f"refs/heads/{branch}")
            if existing_branch.returncode == 0:
                existing_sha = existing_branch.stdout.strip().split()[0].lower()
                if existing_sha != cand_sha:
                    if _candidate_owns_request_branch(store, request_id=rid, branch=branch):
                        return {
                            "ok": False,
                            "error": "local_branch_conflict",
                            "message": (
                                f"Local branch {branch} already exists at a different commit."
                            ),
                        }
                    upd = _git(
                        clone,
                        "update-ref",
                        f"refs/heads/{branch}",
                        cand_sha,
                        existing_sha,
                    )
                    if upd.returncode != 0:
                        return {
                            "ok": False,
                            "error": "local_branch_failed",
                            "message": f"Could not update stranded local branch {branch}.",
                        }
            else:
                mk = _git(clone, "branch", branch, cand_sha)
                if mk.returncode != 0:
                    return {
                        "ok": False,
                        "error": "local_branch_failed",
                        "message": f"Could not create local branch {branch}.",
                    }

            success_metric = entry.get("success_metric") or {}
            metric_name = (
                str(success_metric["name"])
                if isinstance(success_metric, dict) and success_metric.get("name")
                else f"{entry.get('stage') or 'action'}.p50_ms"
            )
            raw_p50 = entry.get("p50_ms")
            baseline_p50 = (
                float(raw_p50)
                if isinstance(raw_p50, (int, float))
                and not isinstance(raw_p50, bool)
                and math.isfinite(raw_p50)
                else None
            )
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
                notes=f"req-{rid}",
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
        finally:
            _delete_ref(clone, private_ref)


def reject_request(
    state_dir: Path,
    *,
    request_id: str,
    reason: str,
    store: ImprovementStore | None = None,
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

        if store is not None:
            reconcile_submitted_requests(state_dir, store, now=ref_utc)
        else:
            db_path = state_dir / "improvement.sqlite3"
            if db_path.exists() and not db_path.is_symlink():
                with ImprovementStore(db_path) as local_store:
                    reconcile_submitted_requests(state_dir, local_store, now=ref_utc)
        expire_open_requests(state_dir, now=ref_utc)
        directory = state_dir / "requests"
        request_path = directory / f"{rid}.json"
        if not request_path.exists() and not request_path.is_symlink():
            return {
                "ok": False,
                "error": "unknown_request_id",
                "message": f"No request found for id {rid}.",
            }
        entry = _read_request_file(request_path, quarantine=True)
        if entry is None:
            return {
                "ok": False,
                "error": "unreadable_request",
                "message": f"Request record {rid} is unreadable or invalid and was quarantined.",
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
