"""Command-line entry point for the CU2 mini improvement loop.

All subcommands run with Python 3.12 standard library only (zero third-party
runtime dependencies required).
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

from .analyzer import detect_recurring_patterns, rank_issues, recompute_affected_runs
from .digest import build_evidence_payload, render_digest_markdown, write_digest_artifacts
from .handoff import reject_request, requests_summary, submit_result
from .loop import (
    DEFAULT_MAX_CANDIDATES_PER_DAY,
    CycleConfig,
    default_proposal_provider,
    mark_candidate_released,
    rollback_candidate,
    run_cycle,
    run_trusted_functional_gate,
    run_trusted_offline_benchmark,
)
from .publish import (
    DEFAULT_EVAL_MIN_SAMPLES,
    DEFAULT_GH_BIN,
    DEFAULT_RELEASE_BRANCH,
    pipeline_summary,
)
from .research import fetch_arxiv_research, lookup_research, seed_baseline_research
from .store import ImprovementStore

__all__ = ["main"]

DEFAULT_STATE_DIR = Path.home() / ".local" / "share" / "cu2-improvement"


def _default_inbox(state_dir: Path) -> Path:
    return state_dir / "inbox"


def _default_digest(state_dir: Path) -> Path:
    return state_dir / "digest"


def _default_db(state_dir: Path) -> Path:
    return state_dir / "improvement.sqlite3"


def _emit(payload: dict[str, Any], *, compact: bool = False) -> None:
    print(json.dumps(payload, indent=None if compact else 2, sort_keys=True))


def _bench_profile_cache(iterations: int) -> dict[str, Any]:
    """Measure real work avoided by the bounded profile cache in normalize.py."""
    from ..learning import normalize

    families = ("orders.search", "workspace.create_draft", "desktop.basic", "orders.search")
    # Uncached / disabled baseline
    normalize.invalidate_profile_cache("manual")
    normalize.set_profile_cache_enabled(False)
    t0 = time.perf_counter()
    for _ in range(iterations):
        for fam in families:
            normalize.load_reviewed_profile(fam)
    baseline_ms = (time.perf_counter() - t0) * 1000.0
    baseline_stats = normalize.profile_cache_stats()

    # Cached enabled measurement
    normalize.set_profile_cache_enabled(True)
    normalize.invalidate_profile_cache("manual")
    normalize.reset_profile_cache_stats()
    t1 = time.perf_counter()
    for _ in range(iterations):
        for fam in families:
            normalize.load_reviewed_profile(fam)
    cached_ms = (time.perf_counter() - t1) * 1000.0
    cached_stats = normalize.profile_cache_stats()

    speedup = round(baseline_ms / cached_ms, 2) if cached_ms > 0 else 0.0
    return {
        "ok": True,
        "iterations": iterations,
        "lookups": iterations * len(families),
        "baseline_ms": round(baseline_ms, 3),
        "cached_ms": round(cached_ms, 3),
        "speedup_x": speedup,
        "baseline_stats": baseline_stats,
        "cached_stats": cached_stats,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deskagent-improvement",
        description="CU2 recurring computer-use telemetry, analysis and improvement loop.",
    )
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    parser.add_argument("--json", action="store_true", help="Emit compact JSON output.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cycle = sub.add_parser("cycle", help="Run one locked ingestion, digest and candidate cycle.")
    p_cycle.add_argument("--inbox-dir", type=Path, default=None)
    p_cycle.add_argument("--digest-dir", type=Path, default=None)
    p_cycle.add_argument("--db-path", type=Path, default=None)
    p_cycle.add_argument("--repo-clone", type=Path, default=None)
    p_cycle.add_argument("--worktrees-dir", type=Path, default=None)
    p_cycle.add_argument("--min-samples", type=int, default=2)
    p_cycle.add_argument(
        "--max-candidates-per-day", type=int, default=DEFAULT_MAX_CANDIDATES_PER_DAY
    )
    p_cycle.add_argument("--cooldown-hours", type=int, default=24)
    p_cycle.add_argument("--baseline-rev", default=None)
    p_cycle.add_argument("--no-prune-inbox", action="store_true")
    p_cycle.add_argument("--no-edits", action="store_true")
    p_cycle.add_argument("--no-fetch", action="store_true")
    p_cycle.add_argument("--no-research", action="store_true")
    p_cycle.add_argument("--publish", action="store_true")
    p_cycle.add_argument("--gh-bin", default=DEFAULT_GH_BIN)
    p_cycle.add_argument("--github-repo", default=None)
    p_cycle.add_argument("--ci-timeout-hours", type=float, default=3.0)
    p_cycle.add_argument("--release-branch", default=DEFAULT_RELEASE_BRANCH)
    p_cycle.add_argument("--eval-min-samples", type=int, default=DEFAULT_EVAL_MIN_SAMPLES)

    p_ingest = sub.add_parser("ingest", help="Drain inbox batches transactionally without editing.")
    p_ingest.add_argument("--inbox-dir", type=Path, default=None)
    p_ingest.add_argument("--no-prune-inbox", action="store_true")

    p_digest = sub.add_parser("digest", help="Write/print digest.md and evidence.json.")
    p_digest.add_argument("--digest-dir", type=Path, default=None)
    p_digest.add_argument("--baseline-rev", default=None)
    p_digest.add_argument("--print-markdown", action="store_true")

    sub.add_parser("status", help="Show loop status, health counters and disabled flags.")
    sub.add_parser("patterns", help="Detect and list recurring verified tool patterns.")
    sub.add_parser("candidates", help="List candidate branches and release/regression states.")
    sub.add_parser("disable", help="Persistently disable automated improvement cycles.")
    sub.add_parser("enable", help="Re-enable automated improvement cycles.")

    p_rel = sub.add_parser("mark-released", help="Mark a tested candidate as released at a rev.")
    p_rel.add_argument("--candidate-id", type=int, required=True)
    p_rel.add_argument("--release-rev", required=True)

    p_rb = sub.add_parser("rollback", help="Roll back a candidate and disable its reuse flag.")
    p_rb.add_argument("--candidate-id", type=int, required=True)
    p_rb.add_argument("--feature-flag", default=None)
    p_rb.add_argument("--reason", default="operator_rollback")

    p_res = sub.add_parser(
        "research", help="Query weekly-rate-limited offline-safe research cache."
    )
    p_res.add_argument("terms", nargs="?", default="")
    p_res.add_argument("--offline", action="store_true")

    p_sub_res = sub.add_parser(
        "submit-result", help="Submit a pushed branch for an open code request."
    )
    p_sub_res.add_argument("--request-id", required=True)
    p_sub_res.add_argument("--branch", required=True)
    p_sub_res.add_argument("--sha", required=True)
    p_sub_res.add_argument("--summary", required=True)
    p_sub_res.add_argument("--repo-clone", type=Path, default=None)
    p_sub_res.add_argument("--remote-name", default="origin")
    p_sub_res.add_argument("--remote-branch", default="main")

    p_rej = sub.add_parser("reject-request", help="Reject an open code request with a reason.")
    p_rej.add_argument("--request-id", required=True)
    p_rej.add_argument("--reason", required=True)

    p_bench = sub.add_parser("bench-cache", help="Benchmark normalize.py bounded profile cache.")
    p_bench.add_argument("--iterations", type=int, default=200)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    state_dir: Path = args.state_dir
    db_path = getattr(args, "db_path", None) or _default_db(state_dir)

    if args.command == "bench-cache":
        _emit(_bench_profile_cache(max(1, int(args.iterations))), compact=args.json)
        return 0

    if args.command == "cycle":
        config = CycleConfig(
            state_dir=state_dir,
            inbox_dir=args.inbox_dir or _default_inbox(state_dir),
            digest_dir=args.digest_dir or _default_digest(state_dir),
            db_path=db_path,
            repo_clone=args.repo_clone,
            worktrees_dir=args.worktrees_dir,
            min_samples=max(1, int(args.min_samples)),
            max_candidates_per_day=max(0, int(args.max_candidates_per_day)),
            cooldown_hours=max(0, int(args.cooldown_hours)),
            baseline_rev=args.baseline_rev,
            prune_inbox=not args.no_prune_inbox,
            enable_edits=not args.no_edits,
            fetch_remote=not args.no_fetch,
            enable_public_research=not args.no_research,
            enable_publish=bool(args.publish),
            gh_bin=str(args.gh_bin),
            github_repo=args.github_repo,
            ci_timeout_s=max(60.0, float(args.ci_timeout_hours) * 3600.0),
            release_branch=str(args.release_branch),
            eval_min_samples=max(1, int(args.eval_min_samples)),
        )
        result = run_cycle(
            config,
            proposal_provider=default_proposal_provider,
            functional_gate=run_trusted_functional_gate,
            benchmark_runner=run_trusted_offline_benchmark,
        )
        _emit(result.to_dict(), compact=args.json)
        return 0

    with ImprovementStore(db_path) as store:
        if args.command == "ingest":
            res = store.ingest_inbox(
                args.inbox_dir or _default_inbox(state_dir),
                prune_processed=not args.no_prune_inbox,
            )
            runs_updated = recompute_affected_runs(store, res.affected_runs)
            payload = res.to_dict()
            payload["runs_updated"] = runs_updated
            _emit(payload, compact=args.json)
            return 0

        if args.command == "digest":
            digest_dir = args.digest_dir or _default_digest(state_dir)
            issues = rank_issues(store, limit=5, baseline_rev=args.baseline_rev)
            md_path, json_path = write_digest_artifacts(
                store, digest_dir, issues=issues, baseline_rev=args.baseline_rev
            )
            if args.print_markdown:
                evidence = build_evidence_payload(
                    store, issues=issues, baseline_rev=args.baseline_rev
                )
                print(render_digest_markdown(evidence))
            else:
                _emit(
                    {"ok": True, "digest_path": str(md_path), "evidence_path": str(json_path)},
                    compact=args.json,
                )
            return 0

        if args.command == "status":
            _emit(
                {
                    "ok": True,
                    "state_dir": str(state_dir),
                    "db_path": str(db_path),
                    "disabled": store.is_disabled(),
                    "disabled_features": store.get_flag("disabled_features", []),
                    "last_cycle_at": store.get_flag("last_cycle_at"),
                    "counts": store.get_summary_counts(),
                    "health": store.list_health(),
                    "pipeline": pipeline_summary(store, state_dir=state_dir),
                    "requests": requests_summary(state_dir, include_notes=True),
                },
                compact=args.json,
            )
            return 0

        if args.command == "patterns":
            patterns = detect_recurring_patterns(store)
            _emit({"ok": True, "patterns": patterns}, compact=args.json)
            return 0

        if args.command == "candidates":
            _emit({"ok": True, "candidates": store.list_candidates()}, compact=args.json)
            return 0

        if args.command == "disable":
            store.set_disabled(True)
            _emit({"ok": True, "disabled": True}, compact=args.json)
            return 0

        if args.command == "enable":
            store.set_disabled(False)
            _emit({"ok": True, "disabled": False}, compact=args.json)
            return 0

        if args.command == "mark-released":
            updated = mark_candidate_released(
                store,
                candidate_id=args.candidate_id,
                release_rev=args.release_rev,
            )
            _emit(
                {"ok": updated, "candidate_id": args.candidate_id, "release_rev": args.release_rev},
                compact=args.json,
            )
            return 0 if updated else 2

        if args.command == "submit-result":
            res_sub = submit_result(
                state_dir,
                store,
                request_id=args.request_id,
                branch=args.branch,
                sha=args.sha,
                summary=args.summary,
                repo_clone=args.repo_clone,
                remote_name=str(args.remote_name),
                remote_branch=str(args.remote_branch),
            )
            _emit(res_sub, compact=args.json)
            return 0 if res_sub.get("ok") else 2

        if args.command == "reject-request":
            res_rej = reject_request(
                state_dir,
                request_id=args.request_id,
                reason=args.reason,
            )
            _emit(res_rej, compact=args.json)
            return 0 if res_rej.get("ok") else 2

        if args.command == "rollback":
            result_rb = rollback_candidate(
                store,
                candidate_id=args.candidate_id,
                feature_flag=args.feature_flag,
                reason=args.reason,
            )
            _emit(result_rb, compact=args.json)
            return 0 if result_rb.get("ok") else 2

        if args.command == "research":
            seed_baseline_research(store)
            if args.terms:
                _emit(
                    lookup_research(
                        store,
                        args.terms,
                        fetcher=None if args.offline else fetch_arxiv_research,
                    ),
                    compact=args.json,
                )
            else:
                rows = store.conn.execute(
                    "SELECT topic_key, generic_terms, fetched_at, evidence_only, offline FROM research_cache ORDER BY topic_key"
                ).fetchall()
                _emit({"ok": True, "entries": [dict(r) for r in rows]}, compact=args.json)
            return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
