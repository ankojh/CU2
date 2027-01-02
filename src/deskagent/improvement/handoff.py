"""Optional, mini-initiated code review requests. No telemetry leaves the mini."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import stat
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .analyzer import RankedIssue
from .schema import atomic_write_private, ensure_private_dir
from .store import ImprovementStore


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


def _eligible(issue: RankedIssue, candidate_sha: str | None) -> bool:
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
    return (
        issue.last_attempt is None
        and issue.count >= 5
        and issue.source_rev != "unknown"
        and (issue.estimated_time_lost_ms >= 1000 or issue.failure_count + issue.timeout_count >= 3)
    )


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
) -> str | None:
    """Called under cycle.lock. Revalidate queued requests before each bounded retry."""
    config = state / "handoff.json"
    if not config.exists() or (state / "PAUSE_EDITS").exists() or (state / "DISABLED").exists():
        return None
    directory = ensure_private_dir(state / "requests")
    day = now.strftime("%Y-%m-%d")
    journal = directory / f"{day}.json"
    entry: dict[str, Any]
    if journal.exists():
        entry = json.loads(journal.read_bytes())
        if entry["base_sha"] != base_sha or entry["attempts"] >= 3:
            return None
        request_id = entry["request_id"]
        if not re.fullmatch("[a-f0-9]{24}", request_id):
            return None
        if (directory / f"{request_id}.result.json").exists() or (
            directory / f"{request_id}.sent"
        ).exists():
            return None
        if not any(
            i.finding_id == entry["finding_id"]
            and i.source_rev == entry["source_rev"]
            and i.host == entry["host"]
            and _eligible(i, entry["candidate_sha"])
            for i in issues
        ):
            return None
    else:
        if (
            status not in {"tested", "no_proposal"}
            or not fresh
            or (status == "tested") != bool(candidate_sha)
        ):
            return None
        issue = next(
            (i for i in issues if _eligible(i, candidate_sha) and _observed(store, fresh, i)), None
        )
        if not issue:
            return None
        request_id = hashlib.sha256(f"{base_sha}:{issue.finding_id}".encode()).hexdigest()[:24]
        request = directory / f"{request_id}.json"
        if request.exists():
            return None
        entry = dict(
            request_id=request_id,
            base_sha=base_sha,
            candidate_sha=candidate_sha,
            finding_id=issue.finding_id,
            host=issue.host,
            source_rev=issue.source_rev,
            created_at=now.isoformat(),
            attempts=0,
        )
        atomic_write_private(request, json.dumps({**entry, "issue": issue.to_dict()}).encode())
    entry["attempts"] += 1
    atomic_write_private(journal, json.dumps(entry).encode())
    if _post(config, request_id):
        atomic_write_private(directory / f"{request_id}.sent", now.isoformat().encode())
        return "improvement_request_sent"
    return "improvement_request_deferred"
