"""Incremental run timing, span merging, ranking, quantiles and pattern mining.

Matches the CU-02 / ``scripts/live_request_results.py`` rules:
- Pairs ``action_start`` / ``action_end`` strictly within the same
  ``(host, run_id, generation)``, unique ``step_id`` and matching ``tool``.
- Merges overlapping action intervals via ``union_spans``.
- Separates human waits (owner takeover / approval card waits) from execution
  and model time.
- Uses the first independently verified change (``change_verified``,
  ``fixture_change`` with ``reason=expected_change``, or exact ``launch_app``
  + ``target_frontmost``) for success timing; missing verification stays
  unknown and is never counted as a fast success.
- Keeps warm/cold runs, releases and hosts comparable.
- Requires >=3 distinct verified runs before recommending a recurring tool
  sequence for reuse, never inferring identical intent.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .schema import utc_now_iso
from .store import ImprovementStore

__all__ = [
    "DEFAULT_MIN_PATTERN_RUNS",
    "DEFAULT_MIN_SAMPLE_COUNT",
    "RankedIssue",
    "StageAggregate",
    "compute_percentile",
    "detect_recurring_patterns",
    "rank_issues",
    "recompute_affected_runs",
    "union_spans",
]

DEFAULT_MIN_SAMPLE_COUNT = 2
DEFAULT_MIN_PATTERN_RUNS = 3
MAX_SAMPLES_PER_BUCKET = 256
_READ_ONLY_TOOLS = frozenset(
    {
        "list_windows",
        "list_apps",
        "get_window_state",
        "get_desktop_state",
        "get_browser_state",
        "list_sessions",
        "get_session",
        "get_cursor_position",
        "get_screen_size",
        "get_config",
        "check_permissions",
        "get_recording_state",
        "get_agent_cursor_state",
        "health_report",
        "get_guide",
        "inspect",
        "read_file",
        "find_files",
    }
)
_SETUP_TOOLS = frozenset({"launch_app", "bring_to_front", "move_cursor"})

# Stage SLA budgets (ms) used to compute excess delay above baseline/target.
_STAGE_TARGET_MS: dict[str, float] = {
    "scene_ready": 150.0,
    "grounding": 200.0,
    "verify_wait": 250.0,
    "hook_wait": 50.0,
    "visual_crop": 150.0,
    "planner_attempt": 1000.0,
    "action": 250.0,
    "profile_lookup": 5.0,
    "scene_cache": 50.0,
    "run_total": 1200.0,
}

_STAGE_CODE_LOCATIONS: dict[str, str] = {
    "scene_ready": "mac/DeskAgent/SceneReader.swift",
    "scene_cache": "mac/DeskAgent/SceneReader.swift",
    "grounding": "mac/DeskAgent/ControlGrounding.swift",
    "verify_wait": "mac/DeskAgent/FastPathVerify.swift",
    "hook_wait": "mac/DeskAgent/ActionGate.swift",
    "visual_crop": "mac/DeskAgent/VisualCrop.swift",
    "planner_attempt": "mac/DeskAgent/CloudPlanner.swift",
    "action": "mac/DeskAgent/PromptAgent.swift",
    "profile_lookup": "src/deskagent/learning/normalize.py",
    "run_total": "mac/DeskAgent/PromptAgent.swift",
}

_STAGE_EXPERIMENTS: dict[str, str] = {
    "scene_ready": "Check AX tree cache invalidation churn and verify SceneReader cache hit rate.",
    "scene_cache": "Audit cache miss reasons (drift/scope/TTL) and keep only safe read-only hits.",
    "grounding": "Narrow candidate scope before re-observation; keep exact unique checks.",
    "verify_wait": "Prefer event/AX wake notifications over polling where supported.",
    "hook_wait": "Inspect lease/gate contention between concurrent steps.",
    "visual_crop": "Skip crop generation when deterministic AX/DOM anchor is unique.",
    "planner_attempt": "Check prompt prefix cache reuse and warm connection ratio.",
    "action": "Measure dispatch-to-verification lag separately from setup steps.",
    "profile_lookup": "Enable bounded semantic profile cache keyed by family and resource revision.",
    "run_total": "Target the single largest stage contributing excess delay above baseline.",
}


@dataclass(frozen=True)
class StageAggregate:
    stage: str
    flow: str
    host: str
    source_rev: str
    warm_class: str
    count: int
    p50_ms: float
    p95_ms: float
    max_ms: float
    mean_ms: float
    timeout_count: int
    incomplete_count: int
    retry_count: int
    excess_delay_ms: float
    top_errors: tuple[tuple[str, int], ...]
    samples_ms: tuple[float, ...]


@dataclass(frozen=True)
class RankedIssue:
    finding_id: str
    stage: str
    flow: str
    host: str
    source_rev: str
    warm_class: str
    count: int
    denominator: int
    p50_ms: float
    p95_ms: float
    baseline_p50_ms: float | None
    delta_ms: float | None
    estimated_time_lost_ms: float
    timeout_count: int
    incomplete_count: int
    retry_count: int
    top_errors: tuple[tuple[str, int], ...]
    confidence: str
    code_location: str
    recommended_experiment: str
    samples_ms: tuple[float, ...]
    last_attempt: dict[str, Any] | None
    failure_count: int = 0

    @property
    def priority_penalty_ms(self) -> float:
        return (
            5000 * self.timeout_count
            + 1000 * self.incomplete_count
            + 250 * (self.failure_count + self.retry_count)
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "stage": self.stage,
            "flow": self.flow,
            "host": self.host,
            "source_rev": self.source_rev,
            "warm_class": self.warm_class,
            "count": self.count,
            "denominator": self.denominator,
            "p50_ms": round(self.p50_ms, 2),
            "p95_ms": round(self.p95_ms, 2),
            "baseline_p50_ms": round(self.baseline_p50_ms, 2)
            if self.baseline_p50_ms is not None
            else None,
            "delta_ms": round(self.delta_ms, 2) if self.delta_ms is not None else None,
            "estimated_time_lost_ms": round(self.estimated_time_lost_ms, 2),
            "timeout_count": self.timeout_count,
            "incomplete_count": self.incomplete_count,
            "retry_count": self.retry_count,
            "failure_count": self.failure_count,
            "excess_delay_ms": round(self.estimated_time_lost_ms, 2),
            "priority_penalty_ms": self.priority_penalty_ms,
            "top_errors": [{"code": k, "count": v} for k, v in self.top_errors],
            "confidence": self.confidence,
            "code_location": self.code_location,
            "recommended_experiment": self.recommended_experiment,
            "samples_ms": [round(x, 2) for x in self.samples_ms[:3]],
            "last_attempt": self.last_attempt,
        }


def union_spans(spans: Iterable[tuple[float, float]]) -> float:
    """Return total merged duration of possibly overlapping ``(start, end)`` spans."""
    cleaned = [(s, e) for s, e in spans if math.isfinite(s) and math.isfinite(e) and e >= s]
    if not cleaned:
        return 0.0
    total = 0.0
    right = -math.inf
    for start, end in sorted(cleaned):
        if start > right:
            total += end - start
            right = end
        elif end > right:
            total += end - right
            right = end
    return total


def compute_percentile(values: list[float], pct: float) -> float:
    """Nearest-rank percentile for finite non-empty numeric lists."""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[rank]


def _summarize_single_run(
    rows: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Build one run_summary row and stage observations for a single (host, run, generation)."""
    ordered = sorted(rows, key=lambda r: (float(r["mono_ms"]), int(r["seq"])))
    first = ordered[0]
    last = ordered[-1]
    host = str(first["host"])
    run_id = str(first["run_id"])
    generation = int(first["generation"])
    source_rev = str(first["source_rev"])
    day_bucket = str(first["day_bucket"])

    run_starts = [r for r in ordered if r["event"] == "run_start"]
    t0_ms = float(run_starts[0]["mono_ms"]) if run_starts else float(first["mono_ms"])
    t_end_ms = float(last["mono_ms"])
    for r in ordered:
        if r["event"] == "result":
            t_end_ms = float(r["mono_ms"])
            break
    duration_ms = max(0.0, t_end_ms - t0_ms)

    input_kind = str((run_starts[0].get("input_kind") if run_starts else None) or "unknown")
    path_kind = str((run_starts[0].get("path_kind") if run_starts else None) or "unknown")
    model_class = str((run_starts[0].get("model_class") if run_starts else None) or "unknown")

    warm_flag: bool | None = None
    for r in ordered:
        flags = json.loads(str(r["flags_json"]))
        if "driver_warm" in flags and type(flags["driver_warm"]) is bool:
            warm_flag = flags["driver_warm"]
            break
    warm_class = "warm" if warm_flag is True else ("cold" if warm_flag is False else "unknown")

    # Pair actions strictly inside same run + generation + unique step_id + matching tool.
    starts_by_step: dict[str, list[dict[str, Any]]] = defaultdict(list)
    ends_by_step: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in ordered:
        if r["mono_ms"] > t_end_ms + 1e-6:
            continue
        step_id = r.get("step_id")
        if not step_id:
            continue
        if r["event"] == "action_start":
            starts_by_step[str(step_id)].append(r)
        elif r["event"] == "action_end":
            ends_by_step[str(step_id)].append(r)

    action_spans: list[tuple[float, float]] = []
    paired_actions: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    tool_sequence: list[str] = []
    retries = 0
    error_code: str | None = None
    stage_obs: list[dict[str, Any]] = []

    for step_id, s_list in starts_by_step.items():
        if len(s_list) != 1:
            continue
        start_ev = s_list[0]
        tool = str(start_ev.get("tool") or "other")
        tool_sequence.append(tool)
        e_list = ends_by_step.get(step_id, [])
        if len(e_list) != 1:
            continue
        end_ev = e_list[0]
        end_tool = str(end_ev.get("tool") or "other")
        if end_tool != tool:
            continue
        s_ms = float(start_ev["mono_ms"])
        e_ms = float(end_ev["mono_ms"])
        if e_ms < s_ms:
            continue
        paired_actions[step_id] = (start_ev, end_ev)
        if tool not in _READ_ONLY_TOOLS:
            action_spans.append((s_ms, e_ms))
        end_flags = json.loads(str(end_ev["flags_json"]))
        end_err = end_ev.get("error_code")
        if end_flags.get("ok") is False and end_err:
            error_code = str(end_err)
        stage_obs.append(
            {
                "stage": "action",
                "flow": tool,
                "duration_ms": max(0.0, e_ms - s_ms),
                "timeout": end_err == "timeout",
                "incomplete": False,
                "retry": False,
                "failure": end_flags.get("ok") is False,
                "error_code": str(end_err) if end_err else None,
            }
        )

    action_time_ms = min(duration_ms, union_spans(action_spans))

    # Separate human waits (owner takeover / approval cards) from model time.
    human_wait_spans: list[tuple[float, float]] = []
    card_shown_at: float | None = None
    for r in ordered:
        if r["event"] == "task_control":
            code = r.get("code")
            if code == "card_shown":
                card_shown_at = float(r["mono_ms"])
            elif (
                code in ("card_answered", "card_declined", "card_expired", "card_cancelled")
                and card_shown_at is not None
            ):
                if float(r["mono_ms"]) >= card_shown_at:
                    human_wait_spans.append((card_shown_at, float(r["mono_ms"])))
                card_shown_at = None
        elif r["event"] == "owner_takeover":
            m = json.loads(str(r["metrics_json"]))
            if "duration_ms" in m:
                t = float(r["mono_ms"])
                human_wait_spans.append((t, t + float(m["duration_ms"])))
    human_wait_ms = union_spans(human_wait_spans)

    verify_wait_ms = 0.0
    hook_wait_ms = 0.0
    interrupted = False
    stopped = False
    timed_out = False
    cache_hits = 0
    cache_misses = 0
    cache_invalidations = 0
    work_avoided = 0
    first_verified_ms: float | None = None
    result_ok = False
    result_outcome: str | None = None
    owner_veto = False

    for r in ordered:
        ev = str(r["event"])
        m = json.loads(str(r["metrics_json"]))
        flags = json.loads(str(r["flags_json"]))
        err = r.get("error_code") or r.get("error_kind") or r.get("reason")

        if ev == "interrupt":
            interrupted = True
        elif ev == "stop_ack":
            stopped = True
        elif ev == "input" or ev == "fault":
            if flags.get("owner_or_unknown") is not False:
                owner_veto = True
        elif ev == "verify_wait":
            dur = float(m.get("duration_ms", m.get("elapsed_ms", 0.0)))
            verify_wait_ms += dur
            retries += max(0, int(m.get("attempts", 1)) - 1)
            stage_obs.append(
                {
                    "stage": "verify_wait",
                    "flow": str(r.get("wake_source") or "unknown"),
                    "duration_ms": dur,
                    "timeout": flags.get("ok") is False and err == "timeout",
                    "incomplete": flags.get("ok") is False,
                    "retry": int(m.get("attempts", 1)) > 1,
                    "error_code": str(err) if flags.get("ok") is False and err else None,
                }
            )
        elif ev == "hook_wait":
            dur = float(m.get("duration_ms", 0.0))
            hook_wait_ms += dur
            stage_obs.append(
                {
                    "stage": "hook_wait",
                    "flow": str(r.get("tool") or "other"),
                    "duration_ms": dur,
                    "timeout": False,
                    "incomplete": False,
                    "retry": False,
                    "error_code": None,
                }
            )
        elif ev == "hook_deny":
            err_s = str(r.get("reason") or "denied")
            if err_s == "timeout":
                timed_out = True
            error_code = err_s
            stage_obs.append(
                {
                    "stage": "hook_wait",
                    "flow": str(r.get("tool") or "other"),
                    "duration_ms": float(m.get("duration_ms", 0.0)),
                    "timeout": err_s == "timeout",
                    "incomplete": True,
                    "retry": False,
                    "error_code": err_s,
                }
            )
        elif ev in ("grounding", "visual_crop"):
            dur = float(m.get("duration_ms", 0.0))
            bad = r.get("outcome") in ("fail", "failed", "error", "timeout")
            if r.get("outcome") == "timeout" or err == "timeout":
                timed_out = True
            stage_obs.append(
                {
                    "stage": ev,
                    "flow": str(r.get("coverage_tier") or r.get("code") or "default"),
                    "duration_ms": dur,
                    "timeout": r.get("outcome") == "timeout" or err == "timeout",
                    "incomplete": bad,
                    "retry": flags.get("reobserved") is True,
                    "error_code": str(err) if bad and err else None,
                }
            )
        elif ev == "planner_attempt":
            attempts = int(m.get("attempts", 1))
            retries += max(0, attempts - 1)
            dur = float(m.get("duration_ms", 0.0))
            measured = "duration_ms" in m
            if not measured and "request_start_ms" in m:
                end_mark = next(
                    (
                        m[k]
                        for k in ("first_valid_tool_ms", "first_byte_ms", "first_dispatch_ms")
                        if k in m
                    ),
                    None,
                )
                if end_mark is not None and float(end_mark) >= float(m["request_start_ms"]):
                    dur = float(end_mark) - float(m["request_start_ms"])
                    measured = True
            bad = r.get("outcome") in ("fail", "failed", "error", "timeout")
            if r.get("error_kind") == "timeout" or r.get("outcome") == "timeout":
                timed_out = True
                error_code = "timeout"
            elif bad and r.get("error_kind"):
                error_code = str(r["error_kind"])
            if r.get("cache_outcome") == "hit":
                cache_hits += 1
            elif r.get("cache_outcome") == "miss":
                cache_misses += 1
            # Token-usage-only records carry no latency sample.
            if not measured and not bad:
                continue
            stage_obs.append(
                {
                    "stage": "planner_attempt",
                    "flow": str(r.get("route") or "unknown"),
                    "duration_ms": dur,
                    "timeout": r.get("error_kind") == "timeout" or r.get("outcome") == "timeout",
                    "incomplete": bad,
                    "retry": attempts > 1,
                    "error_code": str(r.get("error_kind")) if bad and r.get("error_kind") else None,
                }
            )
        elif ev == "scene_ready":
            elapsed = float(r["mono_ms"]) - t0_ms
            dur = max(0.0, elapsed - float(m.get("started_rel_ms", 0)))
            stage_obs.append(
                {
                    "stage": "scene_ready",
                    "flow": path_kind,
                    "duration_ms": dur,
                    "timeout": False,
                    "incomplete": False,
                    "retry": False,
                    "error_code": None,
                }
            )
        elif ev == "cache_event":
            co = r.get("cache_outcome") or r.get("outcome")
            if co == "hit":
                cache_hits += 1
                work_avoided += int(m.get("work_avoided", 1))
            elif co == "miss":
                cache_misses += 1
            elif co == "invalidation":
                cache_invalidations += 1
            stage_obs.append(
                {
                    "stage": str(r.get("tool") or "scene_cache"),
                    "flow": str(co or "unknown"),
                    "duration_ms": float(m.get("duration_ms", 0.0)),
                    "timeout": False,
                    "incomplete": False,
                    "retry": False,
                    "error_code": None,
                }
            )
        elif ev == "result":
            result_ok = flags.get("ok") is True
            result_outcome = str(r.get("outcome") or ("ok" if result_ok else "failed"))
            if result_outcome == "timeout":
                timed_out = True

    # Independent verification timing (CU-02): first verified change only.
    if not interrupted and not stopped and not owner_veto and run_starts:
        for r in ordered:
            ev = str(r["event"])
            at_ms = float(r["mono_ms"])
            if at_ms < t0_ms or at_ms > t_end_ms:
                continue
            step_id = r.get("step_id")
            if ev == "change_verified":
                first_verified_ms = max(0.0, at_ms - t0_ms)
                break
            if ev == "fixture_change" and r.get("reason") == "expected_change" and step_id:
                pair = paired_actions.get(str(step_id))
                if pair and str(pair[0].get("tool") or "") not in _SETUP_TOOLS:
                    first_verified_ms = max(0.0, at_ms - t0_ms)
                    break
            if ev == "target_frontmost" and step_id:
                pair = paired_actions.get(str(step_id))
                if (
                    pair
                    and str(pair[0].get("tool") or "") == "launch_app"
                    and float(pair[1]["mono_ms"]) <= at_ms
                    and json.loads(pair[1]["flags_json"]).get("ok") is True
                ):
                    first_verified_ms = max(0.0, at_ms - t0_ms)
                    break

    verified = first_verified_ms is not None
    if interrupted or stopped:
        outcome = "interrupted"
    elif timed_out:
        outcome = "timeout"
    elif verified:
        outcome = "verified"
    elif result_outcome in ("failed", "fail", "error", "blocked", "refused", "denied"):
        outcome = "failed"
    else:
        # Missing independent verification always stays unknown.
        outcome = "unknown"

    model_time_ms = max(0.0, duration_ms - action_time_ms - human_wait_ms)
    summary = {
        "host": host,
        "run_id": run_id,
        "generation": generation,
        "source_rev": source_rev,
        "day_bucket": day_bucket,
        "input_kind": input_kind,
        "path_kind": path_kind,
        "warm_class": warm_class,
        "model_class": model_class,
        "outcome": outcome,
        "ok": 1 if result_ok and verified else 0,
        "verified": 1 if verified else 0,
        "interrupted": 1 if interrupted or stopped else 0,
        "stopped": 1 if stopped else 0,
        "timed_out": 1 if timed_out else 0,
        "duration_ms": round(duration_ms, 3),
        "action_time_ms": round(action_time_ms, 3),
        "model_time_ms": round(model_time_ms, 3),
        "verify_wait_ms": round(verify_wait_ms, 3),
        "hook_wait_ms": round(hook_wait_ms, 3),
        "human_wait_ms": round(human_wait_ms, 3),
        "first_verified_ms": round(first_verified_ms, 3) if first_verified_ms is not None else None,
        "retries": retries,
        "error_code": error_code,
        "tool_sequence_json": json.dumps(tool_sequence, separators=(",", ":")),
        "cache_hits": cache_hits,
        "cache_misses": cache_misses,
        "cache_invalidations": cache_invalidations,
        "work_avoided": work_avoided,
        "event_count": len(ordered),
        "updated_at": utc_now_iso(),
    }
    return summary, stage_obs


def _rebuild_time_buckets_for_days(
    store: ImprovementStore, keys: set[tuple[str, str, str, str]]
) -> None:
    """Recompute compact time_buckets cleanly for affected (day, host, rev, warm_class) slices."""
    if not keys:
        return
    now_iso = utc_now_iso()
    with store.transaction() as conn:
        for day_bucket, host, source_rev, warm_class in sorted(keys):
            conn.execute(
                """
                DELETE FROM time_buckets
                WHERE day_bucket = ? AND host = ? AND source_rev = ? AND warm_class = ?
                """,
                (day_bucket, host, source_rev, warm_class),
            )
            run_rows = conn.execute(
                """
                SELECT run_id, generation, stages_json FROM run_summaries LEFT JOIN run_observations USING(host,run_id,generation)
                WHERE day_bucket = ? AND host = ? AND source_rev = ? AND warm_class = ?
                """,
                (day_bucket, host, source_rev, warm_class),
            ).fetchall()
            bucket_acc: dict[tuple[str, str], dict[str, Any]] = {}
            for rr in run_rows:
                if rr["stages_json"] is not None:
                    obs = json.loads(rr["stages_json"])
                else:
                    # One-time migration for an existing summary predating the stage cache.
                    ev_rows = conn.execute(
                        "SELECT * FROM events WHERE host = ? AND run_id = ? ORDER BY mono_ms, seq",
                        (host, rr["run_id"]),
                    ).fetchall()
                    if not ev_rows:
                        continue
                    obs = next(
                        (
                            stages
                            for meta, stages in _summarize_generations([dict(e) for e in ev_rows])
                            if meta["generation"] == rr["generation"]
                        ),
                        [],
                    )
                    conn.execute(
                        "INSERT INTO run_observations VALUES (?,?,?,?)",
                        (host, rr["run_id"], rr["generation"], json.dumps(obs)),
                    )
                for item in obs:
                    bk = (str(item["stage"]), str(item["flow"]))
                    acc = bucket_acc.setdefault(
                        bk,
                        {
                            "count": 0,
                            "sum_ms": 0.0,
                            "max_ms": 0.0,
                            "timeout_count": 0,
                            "incomplete_count": 0,
                            "retry_count": 0,
                            "failure_count": 0,
                            "errors": Counter(),
                            "samples": [],
                        },
                    )
                    dur = float(item["duration_ms"])
                    acc["count"] += 1
                    acc["sum_ms"] += dur
                    acc["max_ms"] = max(acc["max_ms"], dur)
                    if item["timeout"]:
                        acc["timeout_count"] += 1
                    if item["incomplete"]:
                        acc["incomplete_count"] += 1
                    if item.get("failure"):
                        acc["failure_count"] += 1
                    if item["retry"]:
                        acc["retry_count"] += 1
                    if item["error_code"]:
                        acc["errors"][str(item["error_code"])] += 1
                    if len(acc["samples"]) < MAX_SAMPLES_PER_BUCKET:
                        acc["samples"].append(round(dur, 3))
            for (stage, flow), acc in bucket_acc.items():
                conn.execute(
                    """
                    INSERT INTO time_buckets(
                        day_bucket, host, source_rev, warm_class, stage, flow,
                        count, sum_ms, max_ms, timeout_count, incomplete_count,
                        retry_count, failure_count, error_counts_json, samples_json, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        day_bucket,
                        host,
                        source_rev,
                        warm_class,
                        stage,
                        flow,
                        int(acc["count"]),
                        round(float(acc["sum_ms"]), 3),
                        round(float(acc["max_ms"]), 3),
                        int(acc["timeout_count"]),
                        int(acc["incomplete_count"]),
                        int(acc["retry_count"]),
                        int(acc["failure_count"]),
                        json.dumps(
                            dict(acc["errors"].most_common(5)),
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                        json.dumps(acc["samples"], separators=(",", ":")),
                        now_iso,
                    ),
                )


def _summarize_generations(
    rows: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    """Keep step pairing generation-local but count each run clock just once."""
    groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[int(row["generation"])].append(row)
    parts = {gen: _summarize_single_run(events) for gen, events in groups.items()}
    # Untagged usage and message records can occupy a separate generation 0.
    # Only the generation containing run_start owns the run's elapsed time.
    start = next((r for r in rows if r["event"] == "run_start"), None)
    if start is None:
        return list(parts.values())
    owner = int(start["generation"])
    end = next(
        (r for r in rows if r["event"] == "result" and r["mono_ms"] >= start["mono_ms"]),
        None,
    )
    last = end or rows[-1]
    elapsed = max(0.0, float(last["mono_ms"]) - float(start["mono_ms"]))
    waits = sum(float(summary["human_wait_ms"]) for summary, _ in parts.values())
    initial = parts[owner][0]
    terminal = parts[int(last["generation"])][0]
    interrupted = any(summary["interrupted"] for summary, _ in parts.values())
    outcome = "interrupted" if interrupted else str(terminal["outcome"])
    if end is None and not interrupted:
        outcome = "incomplete"
    parts[owner][1].append(
        {
            "stage": "run_total",
            "flow": initial["path_kind"],
            "duration_ms": max(0.0, elapsed - waits),
            "run_outcome": outcome,
            "incomplete": end is None or interrupted or outcome == "timeout",
            "failure": outcome == "failed",
            "timeout": outcome == "timeout",
            "retry": any(summary["retries"] for summary, _ in parts.values()),
            "error_code": terminal["error_code"] or initial["error_code"],
        }
    )
    return list(parts.values())


def recompute_affected_runs(
    store: ImprovementStore,
    affected_runs: Iterable[tuple[str, str, int]],
) -> int:
    """Incrementally recompute run_summaries and impacted time_buckets only."""
    targets = sorted({(host, run_id) for host, run_id, _ in affected_runs})
    if not targets:
        return 0
    bucket_slices: set[tuple[str, str, str, str]] = set()
    updated = 0
    with store.transaction() as conn:
        for host, run_id in targets:
            rows = conn.execute(
                """
                SELECT * FROM events
                WHERE host = ? AND run_id = ?
                ORDER BY mono_ms, seq
                """,
                (host, run_id),
            )
            parts = _summarize_generations([dict(r) for r in rows])
            if parts:
                updated += 1
            for summary, observations in parts:
                generation = summary["generation"]
                old = conn.execute(
                    "SELECT day_bucket, host, source_rev, warm_class FROM run_summaries WHERE host=? AND run_id=? AND generation=?",
                    (host, run_id, generation),
                ).fetchone()
                if old is not None:
                    bucket_slices.add(tuple(old))
                conn.execute(
                    """
                    INSERT OR REPLACE INTO run_summaries(
                        host, run_id, generation, source_rev, day_bucket, input_kind,
                        path_kind, warm_class, model_class, outcome, ok, verified,
                        interrupted, stopped, timed_out, duration_ms, action_time_ms,
                        model_time_ms, verify_wait_ms, hook_wait_ms, human_wait_ms,
                        first_verified_ms, retries, error_code, tool_sequence_json,
                        cache_hits, cache_misses, cache_invalidations, work_avoided,
                        event_count, updated_at
                    ) VALUES (
                        ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                    )
                    """,
                    tuple(summary.values()),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO run_observations VALUES (?,?,?,?)",
                    (host, run_id, generation, json.dumps(observations, separators=(",", ":"))),
                )
                bucket_slices.add(
                    (
                        str(summary["day_bucket"]),
                        str(summary["host"]),
                        str(summary["source_rev"]),
                        str(summary["warm_class"]),
                    )
                )
    _rebuild_time_buckets_for_days(store, bucket_slices)
    return updated


def detect_recurring_patterns(
    store: ImprovementStore,
    *,
    min_distinct_runs: int = DEFAULT_MIN_PATTERN_RUNS,
) -> list[dict[str, Any]]:
    """Detect ordered tool sequences across distinct verified runs.

    Duplicate sequences within one run never inflate the count, and identical
    tool sequences never imply identical user intent.
    """
    rows = store.conn.execute(
        "SELECT host, run_id, tool_sequence_json FROM run_summaries WHERE verified = 1"
    ).fetchall()
    seq_runs: dict[tuple[str, ...], set[str]] = defaultdict(set)
    for row in rows:
        seq_list = json.loads(str(row["tool_sequence_json"]))
        if not isinstance(seq_list, list) or len(seq_list) < 2:
            continue
        key = tuple(str(t) for t in seq_list[:12])
        distinct_run = f"{row['host']}:{row['run_id']}"
        seq_runs[key].add(distinct_run)

    now_iso = utc_now_iso()
    results: list[dict[str, Any]] = []
    with store.transaction() as conn:
        conn.execute("DELETE FROM patterns")
        for seq_tuple, run_set in sorted(seq_runs.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            distinct_count = len(run_set)
            pattern_id = (
                "pat_" + hashlib.sha256("|".join(seq_tuple).encode("utf-8")).hexdigest()[:12]
            )
            recommend = 1 if distinct_count >= min_distinct_runs else 0
            note = (
                "Candidate for manual skill review only; identical tool sequences do not imply identical intent."
                if recommend
                else f"Below threshold ({distinct_count}/{min_distinct_runs} distinct verified runs)."
            )
            sample_runs = sorted(run_set)[:3]
            conn.execute(
                """
                INSERT INTO patterns(
                    pattern_id, tool_sequence_json, distinct_run_count,
                    sample_runs_json, verified_only, recommend_reuse, note, updated_at
                ) VALUES (?,?,?,?,?,?,?,?)
                """,
                (
                    pattern_id,
                    json.dumps(list(seq_tuple), separators=(",", ":")),
                    distinct_count,
                    json.dumps(sample_runs, separators=(",", ":")),
                    1,
                    recommend,
                    note,
                    now_iso,
                ),
            )
            if recommend:
                results.append(
                    {
                        "pattern_id": pattern_id,
                        "tool_sequence": list(seq_tuple),
                        "distinct_run_count": distinct_count,
                        "sample_runs": sample_runs,
                        "note": note,
                    }
                )
    return results


def _finding_id(stage: str, flow: str, warm_class: str) -> str:
    return "fnd_" + hashlib.sha256(f"{stage}|{flow}|{warm_class}".encode()).hexdigest()[:12]


def _confidence_label(count: int) -> str:
    if count >= 20:
        return "high"
    if count >= 5:
        return "medium"
    return "low"


def rank_issues(
    store: ImprovementStore,
    *,
    limit: int = 5,
    min_samples: int = DEFAULT_MIN_SAMPLE_COUNT,
    baseline_rev: str | None = None,
) -> list[RankedIssue]:
    """Rank recurring latency/reliability issues across compact time buckets."""
    rows = store.conn.execute("SELECT * FROM time_buckets").fetchall()
    if not rows:
        return []

    grouped: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    baselines: dict[tuple[str, str, str, str], list[float]] = defaultdict(list)

    totals: Counter[tuple[str, str, str, str]] = Counter()
    for r in rows:
        stage = str(r["stage"])
        flow = str(r["flow"])
        host = str(r["host"])
        rev = str(r["source_rev"])
        warm = str(r["warm_class"])
        samples = [float(x) for x in json.loads(str(r["samples_json"]))]
        if baseline_rev and rev == baseline_rev:
            baselines[(host, warm, stage, flow)].extend(samples)
        totals[stage, host, rev, warm] += int(r["count"])
        key = (stage, flow, host, rev, warm)
        acc = grouped.setdefault(
            key,
            {
                "count": 0,
                "sum_ms": 0.0,
                "max_ms": 0.0,
                "timeout_count": 0,
                "incomplete_count": 0,
                "retry_count": 0,
                "failure_count": 0,
                "errors": Counter(),
                "samples": [],
            },
        )
        acc["count"] += int(r["count"])
        acc["sum_ms"] += float(r["sum_ms"])
        acc["max_ms"] = max(acc["max_ms"], float(r["max_ms"]))
        acc["timeout_count"] += int(r["timeout_count"])
        acc["incomplete_count"] += int(r["incomplete_count"])
        acc["retry_count"] += int(r["retry_count"])
        acc["failure_count"] += int(r["failure_count"])
        for ek, ev in json.loads(str(r["error_counts_json"])).items():
            acc["errors"][str(ek)] += int(ev)
        acc["samples"].extend(samples)

    candidates = store.list_candidates(limit=100)
    last_attempt_by_finding: dict[str, dict[str, Any]] = {}
    for cand in candidates:
        fid = str(cand["finding_id"])
        if fid not in last_attempt_by_finding:
            last_attempt_by_finding[fid] = {
                "state": cand["state"],
                "candidate_sha": cand["candidate_sha"],
                "branch_name": cand["branch_name"],
                "evidence_kind": cand["evidence_kind"],
                "delta_pct": cand["delta_pct"],
            }

    issues: list[RankedIssue] = []
    for (stage, flow, host, rev, warm), acc in grouped.items():
        count = int(acc["count"])
        if count < min_samples:
            continue
        samples = sorted(float(x) for x in acc["samples"])
        p50 = compute_percentile(samples, 50.0)
        p95 = compute_percentile(samples, 95.0)
        target = _STAGE_TARGET_MS.get(stage, 250.0)
        excess_ms = sum(max(0.0, x - target) for x in samples)
        # Reliability affects ranking but is not elapsed time. For capped buckets,
        # scale the bounded sample estimate to the observed number of calls.
        if samples:
            excess_ms *= count / len(samples)
        penalty_ms = (
            int(acc["timeout_count"]) * 5000.0
            + int(acc["incomplete_count"]) * 1000.0
            + (int(acc["retry_count"]) + int(acc["failure_count"])) * 250.0
        )
        time_lost = excess_ms + penalty_ms
        if time_lost <= 0.0:
            continue
        base_samples = baselines.get((host, warm, stage, flow))
        base_p50 = compute_percentile(base_samples, 50.0) if base_samples else None
        delta = (p50 - base_p50) if base_p50 is not None else None
        fid = _finding_id(stage, flow, warm)
        issues.append(
            RankedIssue(
                finding_id=fid,
                stage=stage,
                flow=flow,
                host=host,
                source_rev=rev,
                warm_class=warm,
                count=count,
                denominator=totals[stage, host, rev, warm],
                p50_ms=p50,
                p95_ms=p95,
                baseline_p50_ms=base_p50,
                delta_ms=delta,
                estimated_time_lost_ms=excess_ms,
                timeout_count=int(acc["timeout_count"]),
                incomplete_count=int(acc["incomplete_count"]),
                retry_count=int(acc["retry_count"]),
                failure_count=int(acc["failure_count"]),
                top_errors=tuple(acc["errors"].most_common(3)),
                confidence=_confidence_label(count),
                code_location=(
                    "mac/DeskAgent/FrontWindow.swift"
                    if stage == "action" and flow in {"launch_app", "bring_to_front"}
                    else _STAGE_CODE_LOCATIONS.get(stage, "src/deskagent/improvement")
                ),
                recommended_experiment=(
                    "Check the target window immediately before raising it. Compare failed focus calls and p95 launch time on matched runs."
                    if stage == "action" and flow in {"bring_to_front", "launch_app"}
                    else _STAGE_EXPERIMENTS.get(
                        stage, "Reproduce on matched fixture and measure before/after p50/p95."
                    )
                ),
                samples_ms=tuple(samples[-3:]),
                last_attempt=last_attempt_by_finding.get(fid),
            )
        )

    issues.sort(
        key=lambda item: (
            -(item.estimated_time_lost_ms + item.priority_penalty_ms),
            -item.count,
            item.finding_id,
        )
    )
    return issues[: max(1, limit)]
