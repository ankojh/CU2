"""Concise Markdown digest and bounded machine-readable evidence writer.

Caps output to the top 5 ranked issues and 3 sanitized numeric samples each.
Includes cache hit/miss/invalidation totals, recurring verified patterns,
ingestion health, last sync timestamp and candidate state distinguishing
branch tests from deployed evidence.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .analyzer import RankedIssue, rank_issues
from .handoff import is_requestable_code_location, requests_summary
from .publish import pipeline_summary
from .research import sanitize_generic_terms
from .schema import atomic_write_private, is_sensitive_string, utc_now_iso
from .store import ImprovementStore

__all__ = [
    "build_evidence_payload",
    "render_digest_markdown",
    "write_digest_artifacts",
]


def _cache_totals(store: ImprovementStore) -> dict[str, int]:
    row = store.conn.execute(
        """
        SELECT
            COALESCE(SUM(cache_hits), 0) AS hits,
            COALESCE(SUM(cache_misses), 0) AS misses,
            COALESCE(SUM(cache_invalidations), 0) AS invalidations,
            COALESCE(SUM(work_avoided), 0) AS work_avoided
        FROM run_summaries
        """
    ).fetchone()
    if row is None:
        return {"hits": 0, "misses": 0, "invalidations": 0, "work_avoided": 0}
    return {
        "hits": int(row["hits"]),
        "misses": int(row["misses"]),
        "invalidations": int(row["invalidations"]),
        "work_avoided": int(row["work_avoided"]),
    }


def _outcome_totals(store: ImprovementStore) -> dict[str, int]:
    rows = store.conn.execute(
        """
        SELECT json_extract(stages_json, '$[#-1].run_outcome') AS outcome, COUNT(*) AS n
        FROM run_observations WHERE outcome IS NOT NULL GROUP BY outcome
        """
    ).fetchall()
    return {str(r["outcome"]): int(r["n"]) for r in rows}


_KNOWN_HOLD_CODES: frozenset[str] = frozenset(
    {
        "feature_disabled",
        "invalid_candidate_ref",
        "branch_or_commit_missing",
        "too_many_rebases",
        "rebase_conflict",
        "rebase_rev_parse_failed",
        "rebase_empty",
        "rebase_not_descendant",
        "rebase_branch_failed",
        "rebase_multiple_commits",
        "push_rejected_non_ff",
        "merge_gate_failed",
        "revert_target_missing",
        "revert_conflict",
        "revert_empty",
        "revert_commit_failed",
        "revert_rev_parse_failed",
        "revert_branch_failed",
        "revert_gate_failed",
        "revert_held",
        "revert_ci_failed",
        "ci_timeout",
        "checks_failed",
        "checks_unreadable",
        "checks_pending",
        "checks_missing",
        "wrong_sha_or_missing",
        "workflow_missing",
        "workflow_failed",
        "workflow_unreadable",
        "workflow_pending",
        "workflow_ambiguous",
        "workflow_missing_id_or_attempt",
        "jobs_failed",
        "jobs_unreadable",
        "jobs_pending",
        "jobs_missing",
        "gh_invocation_failed",
        "gh_invalid_json",
        "missing_github_repo",
        "malformed_workflow_runs",
        "malformed_workflow_jobs",
        "missing_workflow_runs_list",
        "missing_workflow_jobs_list",
        "malformed_workflow_run_entry",
        "malformed_workflow_job_entry",
        "invalid_sha",
        "invalid_run_identity",
        "non_linear_commit",
        "multiple_commits_from_base",
        "delete_and_add_pair",
        "case_collision",
        "disallowed_path",
        "too_many_files",
        "too_many_lines",
        "binary_file",
        "rename_or_copy",
        "type_change",
        "symlink",
        "submodule",
        "mode_change",
        "empty_diff",
        "sensitive_commit_message",
        "existing_test_modified",
        "existing_test_mid_file_edit",
        "existing_test_redefined",
        "test_file_deleted",
        "test_weakening_mark",
        "test_config_hook",
        "safety_context",
        "safety_scope",
        "safety_hunk",
        "safety_diff",
        "landed_outside_loop",
        "non_utf8_output",
        "unexpected_gate_error",
        "unexpected_pipeline_error",
    }
)


def _safe_hold_code(reason: Any) -> str | None:
    if not isinstance(reason, str) or not reason.strip():
        return None
    parts = [part.strip().lower() for part in reason.split(":") if part.strip()]
    if not parts:
        return None
    head = parts[0]
    if head in _KNOWN_HOLD_CODES:
        return head
    if head.startswith("gh_exit_"):
        return "gh_exit_error"
    return "other"


_SAFE_REPO_REL_RE_DIGEST = re.compile(
    r"^(?:src|mac|scripts|tests|docs|packaging)/[A-Za-z0-9_./-]+(?::\d+)?$"
)


def _assert_sanitized(value: Any) -> None:
    if isinstance(value, str):
        if _SAFE_REPO_REL_RE_DIGEST.fullmatch(value) is not None and ".." not in value:
            return
        if (
            is_sensitive_string(value)
            or "://" in value
            or "-----BEGIN" in value
            or "sk-" in value
            or "ghp_" in value
        ):
            raise ValueError("refusing to emit sensitive string in digest")
    elif isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and is_sensitive_string(k):
                raise ValueError("refusing to emit sensitive key in digest")
            _assert_sanitized(v)
    elif isinstance(value, list):
        for item in value:
            _assert_sanitized(item)


def _reading_for(store: ImprovementStore, issue: RankedIssue) -> dict[str, Any]:
    """Expose only verified-format identifiers and dates, never feed text or arbitrary links."""
    terms = sanitize_generic_terms(f"computer use {issue.stage} {issue.flow} latency")
    row = store.conn.execute(
        "SELECT sources_json, offline FROM research_cache WHERE generic_terms=? LIMIT 1", (terms,)
    ).fetchone()
    papers = []
    if row:
        for entry in json.loads(row["sources_json"])[:3]:
            match = re.fullmatch(
                r"https://arxiv[.]org/abs/([0-9]{4}[.][0-9]{4,5}(?:v[0-9]+)?)",
                str(entry.get("url")),
            )
            date = str(entry.get("date"))
            if match and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
                papers.append({"id": match[1], "date": date})
    return {"offline": bool(row and row["offline"]), "papers": papers}


def build_evidence_payload(
    store: ImprovementStore,
    *,
    issues: list[RankedIssue] | None = None,
    max_issues: int = 5,
    baseline_rev: str | None = None,
) -> dict[str, Any]:
    top_issues = (
        issues[:max_issues]
        if issues is not None
        else rank_issues(store, limit=max_issues, baseline_rev=baseline_rev)
    )
    leading = next((i for i in top_issues if i.stage != "run_total"), None)
    if leading is None and top_issues:
        leading = top_issues[0]
    health = store.list_health()
    last_sync_times = [str(h["last_sync_at"]) for h in health if h.get("last_sync_at")]
    last_sync = max(last_sync_times) if last_sync_times else None
    patterns = store.list_patterns(min_runs=3)[:5]
    candidates = store.list_candidates(limit=10)
    pipeline_data = pipeline_summary(store, state_dir=store.db_path.parent)
    if isinstance(pipeline_data.get("in_flight"), dict):
        pipeline_data["in_flight"]["hold_reason"] = _safe_hold_code(
            pipeline_data["in_flight"].get("hold_reason")
        )
    payload: dict[str, Any] = {
        "v": 1,
        "format": "deskagent.improvement.evidence.v1",
        "generated_at": utc_now_iso(),
        "disabled": store.is_disabled(),
        "last_successful_sync": last_sync,
        "summary_counts": store.get_summary_counts(),
        "outcomes": _outcome_totals(store),
        "reading": _reading_for(store, leading) if leading else None,
        "cache": _cache_totals(store),
        "issues": [
            {
                **issue.to_dict(),
                "needs_person": not is_requestable_code_location(issue.code_location),
            }
            for issue in top_issues[:5]
        ],
        "patterns": [
            {
                "pattern_id": p["pattern_id"],
                "tool_sequence": json.loads(str(p["tool_sequence_json"])),
                "distinct_run_count": int(p["distinct_run_count"]),
                "sample_runs": json.loads(str(p["sample_runs_json"]))[:3],
                "note": p["note"],
            }
            for p in patterns
        ],
        "ingestion_health": health,
        "candidates": [
            {
                "finding_id": c["finding_id"],
                "state": c["state"],
                "evidence_kind": c["evidence_kind"],
                "base_sha": c["base_sha"],
                "candidate_sha": c["candidate_sha"],
                "branch_name": c["branch_name"],
                "metric_name": c["metric_name"],
                "baseline_value": c["baseline_value"],
                "candidate_value": c["candidate_value"],
                "delta_pct": c["delta_pct"],
                "release_rev": c["release_rev"],
                "revert_cmd": c["revert_cmd"],
                "kind": c.get("kind") or "change",
                "merged_sha": c.get("merged_sha"),
                "ci_status": c.get("ci_status"),
                "hold_reason": _safe_hold_code(c.get("hold_reason")),
            }
            for c in candidates
        ],
        "pipeline": pipeline_data,
        "requests": requests_summary(store.db_path.parent, include_notes=False),
        "disabled_features": store.get_flag("disabled_features", []),
        "unverified_live": [
            "Each Swift candidate needs its own macOS build and test before release.",
            "Branch tests are not deployed evidence until a release revision is observed live.",
        ],
    }
    _assert_sanitized(payload)
    return payload


def render_digest_markdown(evidence: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# DeskAgent performance")
    issues = evidence["issues"]
    if issues:
        first = next((i for i in issues if i["stage"] != "run_total"), issues[0])
        name = first["flow"] if first["stage"] == "action" else first["stage"]
        if name == "launch_app":
            name = "app launches"
        lines.extend(
            [
                "",
                f"**Check {name.replace('_', ' ')} first.** Nearest-rank p50 {first['p50_ms']} ms over {first['count']} observations. {first['recommended_experiment']}",
            ]
        )
    if evidence["outcomes"]:
        lines.extend(
            [
                "",
                f"{sum(evidence['outcomes'].values())} runs · "
                + " · ".join(f"{k} {v}" for k, v in sorted(evidence["outcomes"].items())),
            ]
        )
    lines.append("")
    lines.append(f"- **Generated**: `{evidence['generated_at']}`")
    lines.append(f"- **Last successful sync**: `{evidence['last_successful_sync'] or 'never'}`")
    lines.append(f"- **Loop disabled**: `{'yes' if evidence['disabled'] else 'no'}`")
    counts = evidence["summary_counts"]
    lines.append(
        f"- **Stored**: `{counts['events']}` events, `{counts['run_summaries']}` generation summaries, "
        f"batches received `{counts['processed_batches']}` (`{counts['invalid_batches']}` invalid)"
    )
    cache = evidence["cache"]
    lines.append(
        f"- **Cache**: hits=`{cache['hits']}`, misses=`{cache['misses']}`, "
        f"invalidations=`{cache['invalidations']}`, work_avoided=`{cache['work_avoided']}`"
    )
    lines.append("")

    lines.append("## Delays and errors")
    lines.append("")
    if not issues:
        lines.append("No issues exceed the minimum sample threshold yet.")
        lines.append("")
    else:
        for idx, issue in enumerate(issues[:5], start=1):
            base_txt = (
                f"{issue['baseline_p50_ms']} ms (delta {issue['delta_ms']:+} ms)"
                if issue["baseline_p50_ms"] is not None and issue["delta_ms"] is not None
                else "no baseline"
            )
            last_att = issue.get("last_attempt")
            last_txt = (
                f"{last_att['state']} ({last_att['evidence_kind']}, branch={last_att.get('branch_name') or '-'})"
                if isinstance(last_att, dict)
                else "none"
            )
            err_txt = (
                ", ".join(f"{e['code']}({e['count']})" for e in issue["top_errors"])
                if issue["top_errors"]
                else "none"
            )
            lines.append(
                f"### {idx}. `{issue['stage']}` / `{issue['flow']}` "
                f"(`{issue['host']}`, `{issue['warm_class']}`, rev `{issue['source_rev']}`)"
            )
            lines.append(
                f"- **Estimated time lost** above target is {issue['estimated_time_lost_ms']} ms. "
                f"Ranking penalty of {issue['priority_penalty_ms']} is excluded."
            )
            lines.append(
                f"- **Frequency**: {issue['count']} / {issue['denominator']} "
                f"(p50={issue['p50_ms']} ms, p95={issue['p95_ms']} ms, baseline={base_txt})"
            )
            lines.append(
                f"- **Reliability**: timeouts={issue['timeout_count']}, "
                f"incomplete={issue['incomplete_count']}, failures={issue['failure_count']}, retries={issue['retry_count']}, "
                f"top_errors={err_txt}"
            )
            person_suffix = " | **Action**: needs a person" if issue.get("needs_person") else ""
            lines.append(
                f"- **Confidence**: {issue['confidence']} | **Code**: `{issue['code_location']}`{person_suffix}"
            )
            lines.append(f"- **Experiment**: {issue['recommended_experiment']}")
            lines.append(f"- **Samples (ms)**: {issue['samples_ms'][:3]}")
            lines.append(f"- **Last attempt**: {last_txt}")
            lines.append("")

    reading = evidence.get("reading")
    if reading:
        lines.append("## Research for the recommended experiment")
        papers = reading["papers"]
        if papers:
            lines.append(
                "Recent search results to review · "
                + " · ".join(
                    f"[arXiv {paper['id']}](https://arxiv.org/abs/{paper['id']}) ({paper['date']})"
                    for paper in papers
                )
            )
        if reading["offline"]:
            lines.append("The latest lookup failed. Any listed results are from the local cache.")
            if not papers and issues and first["flow"] in {"launch_app", "bring_to_front"}:
                lines.append(
                    "Background reading · [EchoPath](https://arxiv.org/abs/2609.16635) "
                    "(September 2026). Check current window identity before reuse."
                )
        elif not papers:
            lines.append("No dated results available for this topic yet.")
        lines.append("")
    patterns = evidence["patterns"]
    lines.append("## Recurring Verified Tool Patterns (>=3 distinct runs)")
    lines.append("")
    if not patterns:
        lines.append("None meet the 3-distinct-verified-run threshold.")
    else:
        for pat in patterns:
            seq = " -> ".join(pat["tool_sequence"])
            lines.append(
                f"- `{pat['pattern_id']}` ({pat['distinct_run_count']} distinct runs): `{seq}` — {pat['note']}"
            )
    lines.append("")

    health = evidence["ingestion_health"]
    lines.append("## Ingestion Health")
    lines.append("")
    if not health:
        lines.append("No host batches ingested yet.")
    else:
        lines.append(
            "| Host | Last Sync | Batches | Events | Dups | Invalid | Non-User | Gaps | Malformed | Overflow | Unknown |"
        )
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for h in health:
            lines.append(
                f"| `{h['host']}` | `{h['last_sync_at'] or '-'}` | {h['total_batches']} | "
                f"{h['total_events']} | {h['total_duplicates']} | {h['total_invalid_batches']} | "
                f"{h.get('rejected_non_user', 0)} | "
                f"{h['gaps']} | {h['malformed']} | {h['dropped_overflow']} | {h['unknown_events']} |"
            )
    lines.append("")

    pipeline = evidence.get("pipeline")
    if isinstance(pipeline, dict):
        lines.append("## Publish Pipeline")
        lines.append("")
        rel_sha = (pipeline.get("release_branch_sha") or "-")[:12]
        lines.append(
            f"- **Release branch**: `{rel_sha}` (`{pipeline.get('last_release_status') or '-'}`)"
            f" | **Last publish**: `{pipeline.get('last_publish_status') or '-'}`"
            f" | **Paused**: `{'yes' if pipeline.get('paused') else 'no'}`"
        )
        in_flight = pipeline.get("in_flight")
        if isinstance(in_flight, dict):
            lines.append(
                f"- **In flight**: #{in_flight['id']} `{in_flight['kind']}` **{in_flight['state']}**"
                f" branch=`{in_flight.get('branch_name') or '-'}`"
                f" ci=`{in_flight.get('ci_status') or '-'}`"
            )
        lines.append("")

    candidates = evidence["candidates"]
    if candidates:
        lines.append("## Candidate Attempts")
        lines.append("")
        for c in candidates:
            live = c["evidence_kind"] == "deployed"
            result = "awaiting matched observations" if live else "no comparison"
            if c["delta_pct"] is not None:
                source = "live median" if live else "offline estimate"
                result = f"{source} `{c['metric_name']}` {c['delta_pct']:+.2f}%"
            lines.append(
                f"- `{c['finding_id']}` **{c['state']}** (`{c['evidence_kind']}`): "
                f"base=`{c['base_sha'][:8]}`, cand=`{(c['candidate_sha'] or '-')[:8]}`, "
                f"branch=`{c['branch_name'] or '-'}`, {result}"
                + (f", ci=`{c['ci_status']}`" if c.get("ci_status") else "")
                + (f", reason=`{c['hold_reason']}`" if c.get("hold_reason") else "")
            )
        lines.append("")

    requests = evidence.get("requests")
    if isinstance(requests, dict) and (requests.get("open") or requests.get("finished")):
        counts_r = requests.get("counts") or {}
        lines.append("## Code Requests")
        lines.append("")
        lines.append(
            f"- **Open**: `{counts_r.get('open', 0)}/{requests.get('max_open', 1)}`"
            f" | **Created today**: `{requests.get('created_today', 0)}/{requests.get('max_per_day', 3)}`"
            f" | **Submitted**: `{counts_r.get('submitted', 0)}`"
            f" | **Rejected**: `{counts_r.get('rejected', 0)}`"
            f" | **Expired**: `{counts_r.get('expired', 0)}`"
            f" | **Undelivered**: `{counts_r.get('undelivered', 0)}`"
        )
        for req in list(requests.get("open") or []) + list(requests.get("finished") or []):
            sha_part = (
                f", sha=`{str(req['submitted_sha'])[:8]}`" if req.get("submitted_sha") else ""
            )
            lines.append(
                f"- `{req['request_id']}` **{req['status']}** "
                f"(`{req.get('stage') or '-'}` / `{req.get('flow') or '-'}`, "
                f"branch=`{req.get('branch_name') or '-'}`{sha_part})"
            )
        lines.append("")

    if evidence["disabled_features"]:
        lines.append(f"## Disabled Features: `{', '.join(evidence['disabled_features'])}`")
        lines.append("")

    lines.append("## Unverified / Scope Notes")
    lines.append("")
    for note in evidence["unverified_live"]:
        lines.append(f"- {note}")
    lines.append("")
    return "\n".join(lines)


def write_digest_artifacts(
    store: ImprovementStore,
    out_dir: Path,
    *,
    issues: list[RankedIssue] | None = None,
    baseline_rev: str | None = None,
) -> tuple[Path, Path]:
    """Write ``digest.md`` and ``evidence.json`` atomically with mode 0600."""
    evidence = build_evidence_payload(store, issues=issues, baseline_rev=baseline_rev)
    markdown = render_digest_markdown(evidence)
    md_path = out_dir / "digest.md"
    json_path = out_dir / "evidence.json"
    atomic_write_private(md_path, markdown.encode("utf-8"))
    atomic_write_private(
        json_path,
        (json.dumps(evidence, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"),
    )
    return md_path, json_path
