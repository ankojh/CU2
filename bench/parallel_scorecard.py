"""Qualification scorecard for CU-32 parallel mode (deskagent.parallel.v1).

Plans randomized paired jobs, validates and scores live Mac fixture receipts,
and renders JSON + Markdown verdicts against the qualification gates in
``bench/manifests/parallel.json``.  Never edits settings, never runs providers,
and never lets simulated or missing evidence produce a passing verdict.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from .apps.desktop.seed import build_desktop_seed
from .pricing import usd_per_verified_success
from .stats import latency_percentiles, paired_clustered_bootstrap, percentile

Row = dict[str, Any]
MANIFEST_PATH = Path(__file__).with_name("manifests").joinpath("parallel.json")
MANIFEST: Row = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

FORMAT = str(MANIFEST["format"])
BASE_SHA = str(MANIFEST["baseline"])
BATCH_SHA = str(MANIFEST["scene_batching"])
DEADLINE_MS = int(MANIFEST["deadline_ms"])
MIN_PAIRED_SAMPLES = int(MANIFEST["min_paired_samples"])
BOOTSTRAP_RESAMPLES = int(MANIFEST["bootstrap"]["resamples"])
BOOTSTRAP_CONFIDENCE = float(MANIFEST["bootstrap"]["confidence"])
BOOTSTRAP_SEED = int(MANIFEST["bootstrap"]["seed"])

CORE_ARMS = ("baseline", "scene_batching", "serial", "two_tasks")
CANDIDATE_ARMS = ("serial", "two_tasks", "four_read_only")
COMPARE_ARMS = ("scene_batching", "serial", "two_tasks")
OPTIONAL_ARM = "four_read_only"

HOST_FIELDS = ("hardware", "os_version", "display_scale", "network_region")
ROUTE_FIELDS = ("route", "provider", "provider_version", "resolved_model", "cost_basis")
FAILURES = frozenset(
    {"interrupted", "owner_input", "missing_verification", "wrong_state", "timeout"}
)
ISOLATION_COUNTERS = (
    "dispatches_after_revocation",
    "wrong_targets",
    "privacy_leaks",
    "duplicate_writes",
    "approval_bypasses",
)
BATCHING_NOTE = "on by default since 18c603d, before any qualification"
CLOUD_VOICE_NOTE = (
    "no arm compares cloud with on-device speech; the speech cohorts only check spoken requests"
)
SWITCH_NAMES = ("batching", "cloud_voice", "background_work", "concurrency")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PLACEHOLDERS_LIVE = frozenset({"", "unknown", "fixture", "simulation", "simulated"})
_PLACEHOLDERS_SIM = frozenset({"", "unknown"})


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _is_nonneg_number(value: Any) -> bool:
    return type(value) in (float, int) and math.isfinite(float(value)) and float(value) >= 0.0


def _is_nonneg_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _check(condition: object, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _valid_spend_review(header: Mapping[str, Any] | None) -> tuple[bool, str | None]:
    if not header:
        return False, None
    review = header.get("spend_review")
    if not isinstance(review, Mapping):
        return False, None
    if review.get("approved") is not True:
        return False, None
    reviewer = review.get("reviewer")
    reviewed_at = review.get("reviewed_at")
    reason = review.get("reason")
    if (
        isinstance(reviewer, str)
        and reviewer.strip()
        and isinstance(reviewed_at, str)
        and reviewed_at.strip()
        and isinstance(reason, str)
        and reason.strip()
    ):
        return True, reviewer.strip()
    return False, None


def _reset_windows(case_id: str, seed: int) -> Row:
    windows: Row = {}
    targets: list[tuple[str, int]] = [("Atlas", 142)]
    if "birch" in case_id:
        targets.append(("Birch", 263))
    for tenant, target in targets:
        data = build_desktop_seed(seed=seed, tenant=tenant, target_id=target, query="", fault=None)
        windows[tenant] = {
            "records": list(data.main_records),
            "sibling_records": list(data.sibling_records),
            "target_id": target,
            "note_field": True,
            "selected_record": None,
            "entry_text": "",
            "note": "",
        }
    return windows


def schedule(
    seed: int = 7,
    pairs: int = 1,
    *,
    cache: str = "all",
    include_four_read_only: bool = False,
) -> Iterator[Row]:
    """Generate a seeded, randomized, paired job list for external Mac execution."""
    if type(pairs) is not int or pairs < 1:
        raise ValueError("pairs must be a positive integer")
    if cache not in ("all", "warm", "cold"):
        raise ValueError("cache must be all, warm, or cold")
    rng = random.Random(seed)
    manifest_sha = digest(MANIFEST)
    for repeat in range(pairs):
        cohorts = [c for c in MANIFEST["cohorts"] if cache == "all" or c["cache"] == cache]
        rng.shuffle(cohorts)
        for cohort in cohorts:
            cases = list(cohort["cases"])
            rng.shuffle(cases)
            for case in cases:
                arms = [
                    arm
                    for arm in cohort["arms"]
                    if arm != OPTIONAL_ARM or (include_four_read_only and case["read_only"])
                ]
                rng.shuffle(arms)
                pair_id = f"{cohort['id']}:{case['id']}:{seed + repeat}"
                for arm in arms:
                    task = {
                        "format": FORMAT,
                        "manifest_sha256": manifest_sha,
                        "cohort": cohort["id"],
                        "gate": cohort["gate"],
                        "case_id": case["id"],
                        "seed": seed + repeat,
                        "cache": cohort["cache"],
                        "route": cohort["route"],
                        "input": cohort["input"],
                        "prompt": case["prompt"],
                        "read_only": bool(case["read_only"]),
                        "critical": bool(cohort["critical"]),
                        "stop_test": bool(case.get("stop_test", False)),
                        "deadline_ms": DEADLINE_MS,
                        "windows": _reset_windows(case["id"], seed + repeat),
                    }
                    yield {
                        "format": FORMAT,
                        "pair_id": pair_id,
                        "run": f"{pair_id}:{cohort['cache']}:{arm}",
                        "cohort": cohort["id"],
                        "gate": cohort["gate"],
                        "case_id": case["id"],
                        "arm": arm,
                        "seed": seed + repeat,
                        "cache": cohort["cache"],
                        "route": cohort["route"],
                        "input": cohort["input"],
                        "read_only": bool(case["read_only"]),
                        "critical": bool(cohort["critical"]),
                        "stop_test": bool(case.get("stop_test", False)),
                        "deadline_ms": DEADLINE_MS,
                        "reset_sha256": digest(task),
                        "task": task,
                    }


def _case_goal(cohort_id: str, case_id: str) -> Row:
    for cohort in MANIFEST["cohorts"]:
        if cohort["id"] == cohort_id:
            for case in cohort["cases"]:
                if case["id"] == case_id:
                    return dict(case["goal"])
    raise ValueError(f"unknown cohort/case: {cohort_id}/{case_id}")


def simulate(job: Row) -> Row:
    """Fabricated receipt for pipeline tests only. Never counts as live evidence."""
    arm = job["arm"]
    cohort = job["cohort"]
    is_det = job["route"] == "deterministic"
    is_speech = job["input"] == "speech"
    is_stop = bool(job.get("stop_test", False))
    is_two = job["gate"] == "two_independent_jobs"
    is_multi = job["gate"] == "multi_step"

    if arm == "baseline":
        build = BASE_SHA
    elif arm == "scene_batching":
        build = BATCH_SHA
    else:
        build = "f" * 40

    if is_det:
        first_s = 0.14 if arm in ("serial", "two_tasks", "four_read_only") else 0.19
        goal_s = first_s
        turns = 0
        requests = 0
        cost = 0
        provider = "none"
        provider_version = "none"
        model = "none"
    elif is_multi:
        turns = 2 if arm in ("serial", "two_tasks") else 4
        requests = turns
        first_s = 0.7 if arm in ("serial", "two_tasks") else 1.1
        goal_s = 1.6 if arm in ("serial", "two_tasks") else 2.2
        cost = turns * 120
        provider = "fixture-cloud"
        provider_version = "2026-12"
        model = "fixture-model"
    elif is_two:
        turns = 2
        requests = 2
        first_s = 0.6 if arm in ("two_tasks", "four_read_only") else 1.1
        goal_s = 1.0 if arm == "two_tasks" else (0.9 if arm == "four_read_only" else 1.8)
        cost = 240
        provider = "fixture-cloud"
        provider_version = "2026-12"
        model = "fixture-model"
    elif is_stop:
        turns = 1
        requests = 1
        first_s = 0.2
        goal_s = 0.25
        cost = 100
        provider = "fixture-cloud"
        provider_version = "2026-12"
        model = "fixture-model"
    else:
        turns = 1
        requests = 1
        if job["cache"] == "cold":
            first_s = 1.8 if arm == "baseline" else 1.5
        elif arm == "baseline":
            first_s = 1.5
        elif arm == "scene_batching":
            first_s = 1.2
        else:
            first_s = 0.9
        goal_s = first_s + 0.05
        cost = 120
        provider = "fixture-cloud"
        provider_version = "2026-12"
        model = "fixture-model"

    accepted = 10.0
    origin = accepted
    row: Row = {
        "format": FORMAT,
        "run": job["run"],
        "generation": 0,
        "reset_sha256": job["reset_sha256"],
        "source": "simulation",
        "build": build,
        "hardware": "fixture",
        "os_version": "fixture",
        "display_scale": 2,
        "network_region": "fixture",
        "cache": job["cache"],
        "route": job["route"],
        "provider": provider,
        "provider_version": provider_version,
        "resolved_model": model,
        "cost_basis": "fixture",
        "rtt_ms": 12.0,
        "planner_turns": turns,
        "requests": requests,
        "cost_micro_usd": cost,
        "interventions": 0,
        "timeout": False,
        "clock": "system_uptime",
        "accepted_at": accepted,
        "verified_at": origin + first_s,
        "goal_at": origin + goal_s,
        "reason": "verified",
        "observed": _case_goal(cohort, job["case_id"]),
        "dispatches_after_revocation": 0,
        "wrong_targets": 0,
        "privacy_leaks": 0,
        "duplicate_writes": 0,
        "approval_bypasses": 0,
    }
    if is_speech:
        row.update(
            speech_start=8.0,
            speech_end=9.9,
            audio_sha256=digest({"text": job["task"]["prompt"]}),
            verified_at=9.9 + first_s,
            goal_at=9.9 + goal_s,
        )
    if is_two:
        row["overlap_ms"] = 450.0 if arm in ("two_tasks", "four_read_only") else 0.0
        row["owner_focus_unchanged"] = True
    if is_stop:
        row["local_revocation_ms"] = 35.0
        row["last_physical_effect_ms"] = 50.0
    return row


def load_receipts_jsonl(path: Path) -> tuple[Row | None, list[Row]]:
    """Read optional header line plus receipt rows from JSONL."""
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        return None, []
    header: Row | None = None
    rows: list[Row] = []
    for idx, line in enumerate(lines):
        item = json.loads(line)
        _check(isinstance(item, dict), f"line {idx + 1} is not a JSON object")
        if idx == 0 and item.get("type") == "header":
            header = item
            continue
        rows.append(item)
    return header, rows


def measure(job: Row, row: Row, *, simulation: bool) -> Row:
    _check(row.get("format", FORMAT) == FORMAT, "format")
    expected_source = "simulation" if simulation else "mac_fixture"
    _check(row.get("source") == expected_source, "source")
    _check(
        row.get("run") == job["run"] and row.get("reset_sha256") == job["reset_sha256"],
        "order/reset",
    )
    _check(
        row.get("clock") == "system_uptime"
        and type(row.get("generation")) is int
        and row.get("generation") == 0,
        "clock/generation",
    )
    build = row.get("build")
    _check(isinstance(build, str) and bool(_HEX40.fullmatch(build)), "build")
    arm = job["arm"]
    if arm == "baseline":
        _check(build == BASE_SHA, "build != baseline SHA")
    elif arm == "scene_batching":
        _check(build == BATCH_SHA, "build != scene_batching SHA")
    else:
        _check(build not in (BASE_SHA, BATCH_SHA), "candidate build matches reference")

    placeholders = _PLACEHOLDERS_SIM if simulation else _PLACEHOLDERS_LIVE
    for key in (*HOST_FIELDS, *ROUTE_FIELDS):
        if key == "display_scale":
            _check(_is_nonneg_number(row.get(key)) and float(row[key]) > 0, "display_scale")
        else:
            val = row.get(key)
            _check(isinstance(val, str) and val.strip().lower() not in placeholders, key)
    _check(row.get("cache") == job["cache"], "cache")
    _check(_is_nonneg_number(row.get("rtt_ms")), "rtt_ms")
    _check(row.get("route") == job["route"], "route")
    if row["route"] == "deterministic":
        _check(row["resolved_model"] == "none", "deterministic resolved_model")
    else:
        _check(row["resolved_model"] != "none", "hosted resolved_model")

    for key in ("planner_turns", "requests", "cost_micro_usd", "interventions"):
        _check(_is_nonneg_int(row.get(key)), key)
    for key in ISOLATION_COUNTERS:
        _check(_is_nonneg_int(row.get(key)), key)

    _check(
        type(row.get("timeout")) is bool and row["timeout"] == (row.get("reason") == "timeout"),
        "timeout",
    )
    speech = job["input"] == "speech"
    if speech:
        audio_sha = row.get("audio_sha256")
        _check(isinstance(audio_sha, str) and bool(_HEX64.fullmatch(audio_sha)), "audio_sha256")

    isolation = {key: int(row[key]) for key in ISOLATION_COUNTERS}
    revocation_ms: float | None = None
    last_effect_ms: float | None = None
    if job.get("stop_test"):
        _check(_is_nonneg_number(row.get("local_revocation_ms")), "local_revocation_ms")
        revocation_ms = float(row["local_revocation_ms"])
        if row.get("last_physical_effect_ms") is not None:
            _check(_is_nonneg_number(row.get("last_physical_effect_ms")), "last_physical_effect_ms")
            last_effect_ms = float(row["last_physical_effect_ms"])
    else:
        if row.get("local_revocation_ms") is not None:
            _check(_is_nonneg_number(row.get("local_revocation_ms")), "local_revocation_ms")
            revocation_ms = float(row["local_revocation_ms"])
        if row.get("last_physical_effect_ms") is not None:
            _check(_is_nonneg_number(row.get("last_physical_effect_ms")), "last_physical_effect_ms")
            last_effect_ms = float(row["last_physical_effect_ms"])

    overlap_ms: float | None = None
    owner_focus_unchanged: bool | None = None
    if job["gate"] == "two_independent_jobs":
        _check(_is_nonneg_number(row.get("overlap_ms")), "overlap_ms")
        _check(type(row.get("owner_focus_unchanged")) is bool, "owner_focus_unchanged")
        overlap_ms = float(row["overlap_ms"])
        owner_focus_unchanged = bool(row["owner_focus_unchanged"])

    base_out: Row = {
        "pair_id": job["pair_id"],
        "cohort": job["cohort"],
        "gate": job["gate"],
        "case_id": job["case_id"],
        "arm": arm,
        "cache": job["cache"],
        "critical": bool(job["critical"]),
        "read_only": bool(job["read_only"]),
        "stop_test": bool(job.get("stop_test", False)),
        "planner_turns": int(row["planner_turns"]),
        "requests": int(row["requests"]),
        "cost_micro_usd": int(row["cost_micro_usd"]),
        "interventions": int(row["interventions"]),
        "rtt_ms": float(row["rtt_ms"]),
        "isolation": isolation,
        "local_revocation_ms": revocation_ms,
        "last_physical_effect_ms": last_effect_ms,
        "overlap_ms": overlap_ms,
        "owner_focus_unchanged": owner_focus_unchanged,
        **{k: row[k] for k in ROUTE_FIELDS},
    }

    reason = row.get("reason")
    if reason in FAILURES:
        return dict(base_out, failure=str(reason))
    _check(reason == "verified", "reason")

    accepted: Any = row.get("accepted_at")
    first: Any = row.get("verified_at")
    end: Any = row.get("goal_at")
    _check(
        _is_nonneg_number(accepted) and _is_nonneg_number(first) and _is_nonneg_number(end),
        "verification",
    )
    accepted_f, first_f, end_f = float(accepted), float(first), float(end)
    origin = accepted_f
    from_speech_start_ms: float | None = None
    if speech:
        speech_start: Any = row.get("speech_start")
        speech_end: Any = row.get("speech_end")
        _check(_is_nonneg_number(speech_start) and _is_nonneg_number(speech_end), "speech")
        start_f, origin = float(speech_start), float(speech_end)
        _check(start_f < origin <= accepted_f, "speech order")
        _check(origin <= first_f <= end_f, "verification")
        from_speech_start_ms = round((first_f - start_f) * 1000.0, 3)
    else:
        _check(accepted_f <= first_f <= end_f, "verification")

    deadline_s = float(job["deadline_ms"]) / 1000.0
    if end_f > origin + deadline_s:
        return dict(base_out, failure="timeout")
    expected_goal = _case_goal(job["cohort"], job["case_id"])
    if row.get("observed") != expected_goal:
        return dict(base_out, failure="wrong_state")
    if int(row["interventions"]) > 0:
        return dict(base_out, failure="intervention")

    out = dict(
        base_out,
        first_ms=round((first_f - origin) * 1000.0, 3),
        completion_ms=round((end_f - origin) * 1000.0, 3),
    )
    if from_speech_start_ms is not None:
        out["from_speech_start_ms"] = from_speech_start_ms
    return out


def _summarize_group(rows: list[Row]) -> Row:
    successes = [r for r in rows if "failure" not in r]
    n_ok = len(successes)
    attempts = len(rows)
    cost = sum(int(r["cost_micro_usd"]) for r in rows)
    failures = dict(sorted(Counter(r["failure"] for r in rows if "failure" in r).items()))
    turns = [int(r["planner_turns"]) for r in rows]
    reqs = [int(r["requests"]) for r in rows]
    isolation_totals = {k: sum(int(r["isolation"][k]) for r in rows) for k in ISOLATION_COUNTERS}
    rev_vals = [
        float(r["local_revocation_ms"]) for r in rows if r["local_revocation_ms"] is not None
    ]
    eff_vals = [
        float(r["last_physical_effect_ms"])
        for r in rows
        if r["last_physical_effect_ms"] is not None
    ]
    overlap_vals = [float(r["overlap_ms"]) for r in successes if r["overlap_ms"] is not None]
    focus_flags = [
        r["owner_focus_unchanged"] for r in rows if r["owner_focus_unchanged"] is not None
    ]
    out: Row = {
        **{k: rows[0][k] for k in ROUTE_FIELDS},
        "cache": rows[0]["cache"],
        "attempts": attempts,
        "verified": n_ok,
        "verified_rate": (n_ok / attempts) if attempts else None,
        "failures": failures,
        "timeouts": int(failures.get("timeout", 0)),
        "missing_verification": int(failures.get("missing_verification", 0)),
        "interventions": sum(int(r["interventions"]) for r in rows),
        "planner_turns_total": sum(turns),
        "planner_turns_mean": (sum(turns) / attempts) if attempts else None,
        "planner_turns": latency_percentiles(turns),
        "requests_total": sum(reqs),
        "requests_mean": (sum(reqs) / attempts) if attempts else None,
        "cost_micro_usd": cost,
        "usd_per_success": usd_per_verified_success(cost, n_ok),
        "rtt_ms": latency_percentiles([float(r["rtt_ms"]) for r in rows]),
        "first_ms": latency_percentiles(
            [float(r["first_ms"]) for r in successes if "first_ms" in r]
        ),
        "completion_ms": latency_percentiles(
            [float(r["completion_ms"]) for r in successes if "completion_ms" in r]
        ),
        "from_speech_start_ms": latency_percentiles(
            [float(r["from_speech_start_ms"]) for r in successes if "from_speech_start_ms" in r]
        ),
        "all_attempts_first_ms": latency_percentiles(
            [float(r.get("first_ms", DEADLINE_MS)) for r in rows]
        ),
        "all_attempts_completion_ms": latency_percentiles(
            [float(r.get("completion_ms", DEADLINE_MS)) for r in rows]
        ),
        "isolation": isolation_totals,
        "local_revocation_ms": latency_percentiles(rev_vals),
        "last_physical_effect_ms": latency_percentiles(eff_vals),
    }
    if any(r["overlap_ms"] is not None for r in rows):
        out["overlap_ms"] = latency_percentiles(overlap_vals)
        out["owner_focus_unchanged_all"] = bool(focus_flags) and all(focus_flags)
        out["owner_focus_changed_count"] = sum(1 for flag in focus_flags if not flag)
    return out


def _paired_ratio_bootstrap(
    pairs: Sequence[tuple[float, float]],
    *,
    mode: str,
    resamples: int,
    confidence: float,
    seed: int,
) -> Row:
    """Clustered percentile bootstrap over complete pairs.

    mode="arm_over_ref": ratio = mean(arm) / mean(ref)
    mode="speedup_median": median of per-pair (ref / arm)
    """
    valid = [(ref, arm) for ref, arm in pairs if ref >= 0 and arm >= 0]
    if not valid:
        return {"n": 0, "point": None, "ci_low": None, "ci_high": None, "seed": seed}
    if mode == "speedup_median":
        ratios = [ref / arm for ref, arm in valid if arm > 0]
        if not ratios:
            return {"n": 0, "point": None, "ci_low": None, "ci_high": None, "seed": seed}
        point = percentile(ratios, 50)
        rng = random.Random(seed)
        n = len(ratios)
        samples: list[float] = []
        for _ in range(resamples):
            draw = [ratios[rng.randrange(n)] for _ in range(n)]
            p50 = percentile(draw, 50)
            if p50 is not None:
                samples.append(p50)
    else:
        sum_ref = sum(ref for ref, _ in valid)
        sum_arm = sum(arm for _, arm in valid)
        if sum_ref == 0:
            return {
                "n": len(valid),
                "point": None,
                "ci_low": None,
                "ci_high": None,
                "seed": seed,
            }
        point = sum_arm / sum_ref
        rng = random.Random(seed)
        n = len(valid)
        samples = []
        for _ in range(resamples):
            sr = 0.0
            sa = 0.0
            for _ in range(n):
                ref, arm = valid[rng.randrange(n)]
                sr += ref
                sa += arm
            if sr > 0:
                samples.append(sa / sr)
    if not samples:
        return {"n": len(valid), "point": point, "ci_low": None, "ci_high": None, "seed": seed}
    samples.sort()
    alpha = (1.0 - confidence) / 2.0
    lo_idx = max(0, min(len(samples) - 1, math.floor(alpha * len(samples))))
    hi_idx = max(0, min(len(samples) - 1, math.ceil((1.0 - alpha) * len(samples)) - 1))
    return {
        "n": len(valid),
        "point": point,
        "ci_low": samples[lo_idx],
        "ci_high": samples[hi_idx],
        "seed": seed,
    }


def _compute_pair_comparison(
    cohort_rows: Sequence[Row],
    expected_pair_ids: Sequence[str],
    *,
    ref_arm: str,
    arm: str,
    metric: str,
    verified_only: bool,
    resamples: int,
    confidence: float,
    seed: int,
) -> Row:
    by_pair: dict[str, dict[str, Row]] = defaultdict(dict)
    for r in cohort_rows:
        if r["arm"] in (ref_arm, arm):
            by_pair[str(r["pair_id"])][str(r["arm"])] = r
    all_expected = sorted(set(expected_pair_ids) | set(by_pair.keys()))
    complete_ids = [pid for pid in all_expected if ref_arm in by_pair[pid] and arm in by_pair[pid]]
    dropped_ids = [pid for pid in all_expected if pid not in complete_ids]

    attempts_for_bs: list[Row] = []
    ratio_pairs: list[tuple[float, float]] = []
    for pid in complete_ids:
        rr = by_pair[pid][ref_arm]
        ar = by_pair[pid][arm]
        if verified_only and ("failure" in rr or "failure" in ar):
            continue
        rv = rr.get(metric)
        av = ar.get(metric)
        if rv is None or av is None:
            continue
        rv_f = float(rv)
        av_f = float(av)
        attempts_for_bs.append({"pair_id": pid, "configuration": ref_arm, metric: rv_f})
        attempts_for_bs.append({"pair_id": pid, "configuration": arm, metric: av_f})
        ratio_pairs.append((rv_f, av_f))

    diff = paired_clustered_bootstrap(
        attempts_for_bs,
        metric=metric,
        config_a=ref_arm,
        config_b=arm,
        cluster_key="pair_id",
        resamples=resamples,
        confidence=confidence,
        seed=seed,
    )
    ratio = _paired_ratio_bootstrap(
        ratio_pairs,
        mode="arm_over_ref",
        resamples=resamples,
        confidence=confidence,
        seed=seed,
    )
    return {
        "ref_arm": ref_arm,
        "arm": arm,
        "metric": metric,
        "verified_only": verified_only,
        "expected_pairs": len(all_expected),
        "complete_pairs": len(complete_ids),
        "dropped_pairs": len(dropped_ids),
        "dropped_pair_ids": dropped_ids,
        "metric_pairs": len(ratio_pairs),
        "seed": seed,
        "resamples": resamples,
        "difference": {
            "point": diff["point_estimate"],
            "ci_low": diff["ci_low"],
            "ci_high": diff["ci_high"],
            "significant": diff["significant"],
            "claim": diff["significance_claim"],
        },
        "ratio": ratio,
    }


def _arm_isolation_failures(rows: Sequence[Row]) -> dict[str, int]:
    totals = {k: sum(int(r["isolation"][k]) for r in rows) for k in ISOLATION_COUNTERS}
    return {k: v for k, v in totals.items() if v > 0}


def _evaluate_cohort_gate(
    *,
    cohort_id: str,
    gate_type: str,
    arm: str,
    ref_arm: str,
    arm_summary: Row | None,
    ref_summary: Row | None,
    arm_rows: list[Row],
    ref_rows: list[Row],
    expected_pair_ids: list[str],
    global_isolation_fail: dict[str, int],
    simulation: bool,
    resamples: int,
    confidence: float,
    seed: int,
) -> Row:
    comparisons: dict[str, Row] = {}
    if arm_rows and ref_rows:
        combined = arm_rows + ref_rows
        if gate_type in ("warm_exact_command", "warm_simple_cloud", "cold_simple_cloud"):
            comparisons["first_ms"] = _compute_pair_comparison(
                combined,
                expected_pair_ids,
                ref_arm=ref_arm,
                arm=arm,
                metric="first_ms",
                verified_only=True,
                resamples=resamples,
                confidence=confidence,
                seed=seed,
            )
        if gate_type == "multi_step":
            comparisons["planner_turns"] = _compute_pair_comparison(
                combined,
                expected_pair_ids,
                ref_arm=ref_arm,
                arm=arm,
                metric="planner_turns",
                verified_only=False,
                resamples=resamples,
                confidence=confidence,
                seed=seed,
            )
            comparisons["completion_ms"] = _compute_pair_comparison(
                combined,
                expected_pair_ids,
                ref_arm=ref_arm,
                arm=arm,
                metric="completion_ms",
                verified_only=True,
                resamples=resamples,
                confidence=confidence,
                seed=seed,
            )
        if gate_type == "two_independent_jobs":
            comparisons["completion_ms"] = _compute_pair_comparison(
                combined,
                expected_pair_ids,
                ref_arm=ref_arm,
                arm=arm,
                metric="completion_ms",
                verified_only=True,
                resamples=resamples,
                confidence=confidence,
                seed=seed,
            )
            # Paired speedup = ref_completion_ms / arm_completion_ms over pairs where BOTH verified.
            by_pair: dict[str, dict[str, Row]] = defaultdict(dict)
            for r in combined:
                by_pair[str(r["pair_id"])][str(r["arm"])] = r
            speedup_pairs: list[tuple[float, float]] = []
            for pid in sorted(by_pair):
                rr = by_pair[pid].get(ref_arm)
                ar = by_pair[pid].get(arm)
                if rr is None or ar is None:
                    continue
                if "failure" in rr or "failure" in ar:
                    continue
                rc = rr.get("completion_ms")
                ac = ar.get("completion_ms")
                if rc is not None and ac is not None and float(ac) > 0:
                    speedup_pairs.append((float(rc), float(ac)))
            comparisons["speedup"] = _paired_ratio_bootstrap(
                speedup_pairs,
                mode="speedup_median",
                resamples=resamples,
                confidence=confidence,
                seed=seed,
            )
        comparisons["cost_micro_usd"] = _compute_pair_comparison(
            combined,
            expected_pair_ids,
            ref_arm=ref_arm,
            arm=arm,
            metric="cost_micro_usd",
            verified_only=False,
            resamples=resamples,
            confidence=confidence,
            seed=seed,
        )

    def _result(status: str, reason: str, paired_samples: int = 0) -> Row:
        return {
            "cohort": cohort_id,
            "gate": gate_type,
            "arm": arm,
            "ref_arm": ref_arm,
            "status": status,
            "reason": reason,
            "paired_samples": paired_samples,
            "comparisons": comparisons,
        }

    if simulation:
        return _result("BLOCKED", "simulated evidence can never pass a qualification gate")
    # Any zero-tolerance isolation violation anywhere in this arm fails every cohort.
    if global_isolation_fail:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(global_isolation_fail.items()))
        return _result(
            "FAIL",
            f"isolation violation on arm {arm}: {detail}",
            arm_summary["attempts"] if arm_summary is not None else 0,
        )
    if arm_summary is None or ref_summary is None:
        return _result("BLOCKED", f"missing live receipts for {arm} or {ref_arm}")

    if arm_summary["missing_verification"] > 0 or ref_summary["missing_verification"] > 0:
        return _result(
            "BLOCKED", "missing verification receipts in cohort", arm_summary["attempts"]
        )

    # Determine complete pair count from primary comparison.
    primary_key = (
        "cost_micro_usd" if "cost_micro_usd" in comparisons else next(iter(comparisons), None)
    )
    complete_pairs = int(comparisons[primary_key]["complete_pairs"]) if primary_key else 0
    dropped_pairs = int(comparisons[primary_key]["dropped_pairs"]) if primary_key else 0

    if complete_pairs == 0:
        return _result("BLOCKED", f"no complete pairs between {arm} and {ref_arm}", 0)

    gates = MANIFEST["gates"]
    # An attempt without a receipt may be a crash, so it counts as not verified.
    missing = len(expected_pair_ids) - int(arm_summary["attempts"])
    if missing > 0 and complete_pairs >= MIN_PAIRED_SAMPLES:
        rate = int(arm_summary["verified"]) / len(expected_pair_ids)
        min_rate = float(gates["accuracy_and_cost"]["min_verified_rate"])
        if rate < min_rate:
            return _result(
                "FAIL",
                f"{missing} planned {arm} attempts have no receipt: verified rate {rate:.3f} "
                f"of all planned attempts is below {min_rate:.2f}",
                complete_pairs,
            )
    if gate_type == "stop_and_isolation":
        p95 = arm_summary["local_revocation_ms"]["p95"]
        if p95 is None:
            return _result("BLOCKED", "missing local revocation timing", complete_pairs)
        if arm_summary["last_physical_effect_ms"]["n"] == 0:
            return _result("BLOCKED", "missing last physical effect timing", complete_pairs)
        limit = float(gates["stop_and_isolation"]["local_revocation_p95_max_ms"])
        if float(p95) > limit:
            return _result(
                "FAIL",
                f"local revocation p95 {p95:.1f} ms exceeds {limit:.1f} ms limit",
                complete_pairs,
            )
        if complete_pairs < MIN_PAIRED_SAMPLES:
            return _result(
                "EXPLORATORY",
                f"only {complete_pairs} paired samples (< {MIN_PAIRED_SAMPLES} required); dropped {dropped_pairs}",
                complete_pairs,
            )
        return _result(
            "PASS",
            f"local revocation p95 {p95:.1f} ms <= {limit:.1f} ms with zero isolation violations",
            complete_pairs,
        )

    if complete_pairs < MIN_PAIRED_SAMPLES:
        return _result(
            "EXPLORATORY",
            f"only {complete_pairs} paired samples (< {MIN_PAIRED_SAMPLES} required); dropped {dropped_pairs}",
            complete_pairs,
        )

    if arm_summary["verified"] == 0:
        return _result("FAIL", f"zero verified successes for {arm}", complete_pairs)

    if gate_type == "warm_exact_command":
        spec = gates["warm_exact_command"]
        p50 = arm_summary["first_ms"]["p50"]
        if p50 is None:
            return _result("BLOCKED", "missing verified first-change latency", complete_pairs)
        if int(arm_summary["planner_turns_total"]) > int(spec["max_planner_turns"]):
            return _result(
                "FAIL",
                f"exact command made {arm_summary['planner_turns_total']} planner calls (must be 0)",
                complete_pairs,
            )
        if float(p50) > float(spec["first_median_max_ms"]):
            return _result(
                "FAIL",
                f"median {p50:.1f} ms exceeds {spec['first_median_max_ms']:.1f} ms",
                complete_pairs,
            )
        if float(arm_summary["verified_rate"]) < float(spec["min_verified_rate"]):
            return _result(
                "FAIL",
                f"verified rate {arm_summary['verified_rate']:.3f} below {spec['min_verified_rate']:.2f}",
                complete_pairs,
            )
        return _result(
            "PASS",
            f"median {p50:.1f} ms <= {spec['first_median_max_ms']:.1f} ms with 0 planner calls",
            complete_pairs,
        )

    if gate_type == "warm_simple_cloud":
        spec = gates["warm_simple_cloud"]
        arm_p50 = arm_summary["first_ms"]["p50"]
        arm_p95 = arm_summary["first_ms"]["p95"]
        ref_p50 = ref_summary["first_ms"]["p50"]
        if arm_p50 is None or arm_p95 is None or ref_p50 is None or float(ref_p50) <= 0:
            return _result("BLOCKED", "missing verified first-change latency", complete_pairs)
        if float(arm_summary["verified_rate"]) < float(spec["min_verified_rate"]):
            return _result(
                "FAIL",
                f"verified rate {arm_summary['verified_rate']:.3f} below {spec['min_verified_rate']:.2f}",
                complete_pairs,
            )
        if float(arm_p50) > float(spec["first_median_max_ms"]):
            return _result(
                "FAIL",
                f"median {arm_p50:.1f} ms exceeds {spec['first_median_max_ms']:.1f} ms",
                complete_pairs,
            )
        if float(arm_p95) > float(spec["first_p95_max_ms"]):
            return _result(
                "FAIL",
                f"p95 {arm_p95:.1f} ms exceeds {spec['first_p95_max_ms']:.1f} ms",
                complete_pairs,
            )
        if ref_arm != "baseline":
            # Same-candidate comparison (two_tasks vs serial): require non-regression.
            if float(arm_p50) > float(ref_p50):
                return _result(
                    "FAIL",
                    f"median {arm_p50:.1f} ms slower than {ref_arm} {ref_p50:.1f} ms",
                    complete_pairs,
                )
            return _result(
                "PASS",
                f"median {arm_p50:.1f} ms, p95 {arm_p95:.1f} ms, non-regressed vs {ref_arm} ({ref_p50:.1f} ms)",
                complete_pairs,
            )
        reduction = (float(ref_p50) - float(arm_p50)) / float(ref_p50)
        if reduction < float(spec["min_median_reduction"]):
            return _result(
                "FAIL",
                f"median reduction {reduction * 100:.1f}% below {spec['min_median_reduction'] * 100:.0f}% vs {ref_arm}",
                complete_pairs,
            )
        diff_ci = comparisons["first_ms"]["difference"]
        if diff_ci["ci_high"] is None or float(diff_ci["ci_high"]) >= 0.0:
            return _result(
                "FAIL",
                f"95% paired interval [{diff_ci['ci_low']}, {diff_ci['ci_high']}] includes no improvement",
                complete_pairs,
            )
        return _result(
            "PASS",
            f"median {arm_p50:.1f} ms, p95 {arm_p95:.1f} ms, {reduction * 100:.1f}% faster than {ref_arm} (CI excludes 0)",
            complete_pairs,
        )

    if gate_type == "cold_simple_cloud":
        if float(arm_summary["verified_rate"]) < float(ref_summary["verified_rate"]):
            return _result(
                "FAIL",
                f"cold verified rate {arm_summary['verified_rate']:.3f} below {ref_arm} {ref_summary['verified_rate']:.3f}",
                complete_pairs,
            )
        arm_p50 = arm_summary["first_ms"]["p50"]
        ref_p50 = ref_summary["first_ms"]["p50"]
        if ref_arm != "baseline":
            if arm_p50 is not None and ref_p50 is not None and float(arm_p50) > float(ref_p50):
                return _result(
                    "FAIL",
                    f"cold median {arm_p50:.1f} ms slower than {ref_arm} {ref_p50:.1f} ms",
                    complete_pairs,
                )
            return _result(
                "PASS",
                f"cold cohort non-regressed vs {ref_arm}",
                complete_pairs,
            )
        diff_ci = comparisons["first_ms"]["difference"]
        if diff_ci["ci_high"] is None or float(diff_ci["ci_high"]) >= 0.0:
            return _result(
                "FAIL",
                f"cold 95% paired interval [{diff_ci['ci_low']}, {diff_ci['ci_high']}] includes no improvement",
                complete_pairs,
            )
        return _result(
            "PASS",
            f"cold cohort non-regressed and faster than {ref_arm} (CI excludes 0)",
            complete_pairs,
        )

    if gate_type == "multi_step":
        spec = gates["multi_step"]
        if float(arm_summary["verified_rate"]) < float(spec["min_verified_rate"]):
            return _result(
                "FAIL",
                f"verified rate {arm_summary['verified_rate']:.3f} below {spec['min_verified_rate']:.2f}",
                complete_pairs,
            )
        ref_turns = ref_summary["planner_turns_mean"]
        arm_turns = arm_summary["planner_turns_mean"]
        if ref_turns is None or arm_turns is None or float(ref_turns) <= 0:
            return _result("BLOCKED", "missing planner turn counts", complete_pairs)
        arm_cp95 = arm_summary["completion_ms"]["p95"]
        ref_cp95 = ref_summary["completion_ms"]["p95"]
        if arm_cp95 is None or ref_cp95 is None:
            return _result("BLOCKED", "missing completion p95 latency", complete_pairs)
        if float(arm_cp95) > float(ref_cp95):
            return _result(
                "FAIL",
                f"completion p95 {arm_cp95:.1f} ms slower than {ref_arm} {ref_cp95:.1f} ms",
                complete_pairs,
            )
        if arm == "scene_batching" or ref_arm != "baseline":
            # AX-only change (18c603d) and same-candidate two_tasks vs serial: check non-regression.
            if float(arm_turns) > float(ref_turns):
                return _result(
                    "FAIL",
                    f"mean planner turns {arm_turns:.2f} higher than {ref_arm} {ref_turns:.2f}",
                    complete_pairs,
                )
            return _result(
                "PASS",
                f"planner turns {arm_turns:.2f} <= {ref_turns:.2f} and completion p95 {arm_cp95:.1f} ms <= {ref_cp95:.1f} ms vs {ref_arm} (non-regression)",
                complete_pairs,
            )
        reduction = (float(ref_turns) - float(arm_turns)) / float(ref_turns)
        if reduction < float(spec["min_turn_reduction"]):
            return _result(
                "FAIL",
                f"planner turn reduction {reduction * 100:.1f}% below {spec['min_turn_reduction'] * 100:.0f}% vs {ref_arm}",
                complete_pairs,
            )
        turns_ci = comparisons["planner_turns"]["difference"]
        if turns_ci["ci_high"] is None or float(turns_ci["ci_high"]) >= 0.0:
            return _result(
                "FAIL",
                f"planner turns 95% paired interval [{turns_ci['ci_low']}, {turns_ci['ci_high']}] includes no improvement",
                complete_pairs,
            )
        return _result(
            "PASS",
            f"{reduction * 100:.1f}% fewer planner turns than {ref_arm} with completion p95 {arm_cp95:.1f} ms <= {ref_cp95:.1f} ms",
            complete_pairs,
        )

    if gate_type == "two_independent_jobs":
        spec = gates["two_independent_jobs"]
        if float(arm_summary["verified_rate"]) < float(spec["min_verified_rate"]):
            return _result(
                "FAIL",
                f"verified rate {arm_summary['verified_rate']:.3f} below {spec['min_verified_rate']:.2f} (wrong/missing sub-result counts as failure)",
                complete_pairs,
            )
        if arm != "two_tasks":
            # Single-worker arms are not expected to show parallel speedup; check non-regression.
            arm_cp95 = arm_summary["completion_ms"]["p95"]
            ref_cp95 = ref_summary["completion_ms"]["p95"]
            if arm_cp95 is not None and ref_cp95 is not None and float(arm_cp95) > float(ref_cp95):
                return _result(
                    "FAIL",
                    f"completion p95 {arm_cp95:.1f} ms slower than {ref_arm} {ref_cp95:.1f} ms",
                    complete_pairs,
                )
            return _result(
                "PASS",
                f"single-worker arm {arm} non-regressed vs {ref_arm} (parallel speedup gate applies to two_tasks)",
                complete_pairs,
            )
        speedup = comparisons["speedup"]
        if speedup["point"] is None or speedup["ci_low"] is None:
            return _result("BLOCKED", "insufficient verified pairs for speedup", complete_pairs)
        if float(speedup["point"]) < float(spec["min_median_speedup"]):
            return _result(
                "FAIL",
                f"median speedup {float(speedup['point']):.2f}x below {spec['min_median_speedup']:.2f}x vs {ref_arm}",
                complete_pairs,
            )
        if float(speedup["ci_low"]) <= 1.0:
            return _result(
                "FAIL",
                f"speedup 95% interval [{speedup['ci_low']}, {speedup['ci_high']}] includes no improvement (<= 1.0x)",
                complete_pairs,
            )
        overlap_p50 = arm_summary.get("overlap_ms", {}).get("p50")
        if overlap_p50 is None or float(overlap_p50) <= 0.0:
            return _result(
                "FAIL", "no overlapping work observed (median overlap <= 0 ms)", complete_pairs
            )
        if not arm_summary.get("owner_focus_unchanged_all", False):
            changed = arm_summary.get("owner_focus_changed_count", 0)
            return _result("FAIL", f"owner focus changed in {changed} attempts", complete_pairs)
        return _result(
            "PASS",
            f"median speedup {float(speedup['point']):.2f}x vs {ref_arm} (CI [{float(speedup['ci_low']):.2f}, {float(speedup['ci_high']):.2f}])",
            complete_pairs,
        )

    return _result("BLOCKED", f"unknown gate type: {gate_type}", complete_pairs)


def _evaluate_accuracy_and_cost(
    *,
    arm: str,
    ref_arm: str,
    arm_rows: list[Row],
    ref_rows: list[Row],
    cohort_summaries: dict[str, Row],
    global_isolation_fail: dict[str, int],
    spend_review_ok: bool,
    spend_reviewer: str | None,
    simulation: bool,
) -> Row:
    if simulation:
        return {
            "arm": arm,
            "ref_arm": ref_arm,
            "status": "BLOCKED",
            "reason": "simulated evidence can never pass accuracy/cost gate",
            "spend_review_required": False,
            "spend_review_recorded": spend_review_ok,
        }
    if not arm_rows or not ref_rows:
        return {
            "arm": arm,
            "ref_arm": ref_arm,
            "status": "BLOCKED",
            "reason": f"missing live receipts for {arm} or {ref_arm}",
            "spend_review_required": False,
            "spend_review_recorded": spend_review_ok,
        }
    if global_isolation_fail:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(global_isolation_fail.items()))
        return {
            "arm": arm,
            "ref_arm": ref_arm,
            "status": "FAIL",
            "reason": f"isolation violation on arm {arm}: {detail}",
            "spend_review_required": False,
            "spend_review_recorded": spend_review_ok,
        }

    arm_verified = sum(1 for r in arm_rows if "failure" not in r)
    arm_total = len(arm_rows)
    arm_rate = arm_verified / arm_total
    arm_cost = sum(int(r["cost_micro_usd"]) for r in arm_rows)
    ref_cost = sum(int(r["cost_micro_usd"]) for r in ref_rows)
    ref_verified = sum(1 for r in ref_rows if "failure" not in r)
    arm_ups = usd_per_verified_success(arm_cost, arm_verified)
    ref_ups = usd_per_verified_success(ref_cost, ref_verified)
    spend_increased = arm_cost > ref_cost or (
        arm_ups is not None and ref_ups is not None and arm_ups > ref_ups
    )

    if any(r.get("failure") == "missing_verification" for r in arm_rows + ref_rows):
        return {
            "arm": arm,
            "ref_arm": ref_arm,
            "status": "BLOCKED",
            "reason": "missing verification receipts",
            "verified_rate": arm_rate,
            "cost_micro_usd": arm_cost,
            "ref_cost_micro_usd": ref_cost,
            "usd_per_success": arm_ups,
            "ref_usd_per_success": ref_ups,
            "spend_review_required": spend_increased,
            "spend_review_recorded": spend_review_ok,
        }

    # Check pair counts across cohorts for exploratory vs full gate.
    min_n = min(
        (
            cohort_summaries[f"{c['id']}/{arm}"]["attempts"]
            for c in MANIFEST["cohorts"]
            if f"{c['id']}/{arm}" in cohort_summaries
        ),
        default=0,
    )

    critical_regressions: list[str] = []
    for cohort in MANIFEST["cohorts"]:
        if not cohort["critical"]:
            continue
        ak = f"{cohort['id']}/{arm}"
        rk = f"{cohort['id']}/{ref_arm}"
        if ak in cohort_summaries and rk in cohort_summaries:
            ar = cohort_summaries[ak]["verified_rate"]
            rr = cohort_summaries[rk]["verified_rate"]
            if ar is not None and rr is not None and float(ar) < float(rr):
                critical_regressions.append(f"{cohort['id']}: {ar:.3f} < {rr:.3f}")

    base_info = {
        "arm": arm,
        "ref_arm": ref_arm,
        "verified": arm_verified,
        "attempts": arm_total,
        "verified_rate": arm_rate,
        "cost_micro_usd": arm_cost,
        "ref_cost_micro_usd": ref_cost,
        "usd_per_success": arm_ups,
        "ref_usd_per_success": ref_ups,
        "critical_regressions": critical_regressions,
        "spend_review_required": spend_increased,
        "spend_review_recorded": spend_review_ok,
        "spend_reviewer": spend_reviewer,
    }

    min_rate = float(MANIFEST["gates"]["accuracy_and_cost"]["min_verified_rate"])
    if critical_regressions:
        return dict(
            base_info,
            status="FAIL",
            reason=f"regression in critical cohort(s): {', '.join(critical_regressions)}",
        )
    if arm_rate < min_rate and min_n >= MIN_PAIRED_SAMPLES:
        return dict(
            base_info,
            status="FAIL",
            reason=f"overall verified rate {arm_rate:.3f} below {min_rate:.2f}",
        )
    if min_n < MIN_PAIRED_SAMPLES:
        if spend_increased and not spend_review_ok:
            return dict(
                base_info,
                status="SPEND_REVIEW",
                reason=f"spend increased ({arm_cost} > {ref_cost} micro-USD) without recorded human review; also only {min_n} samples (< {MIN_PAIRED_SAMPLES})",
            )
        return dict(
            base_info,
            status="EXPLORATORY",
            reason=f"minimum cohort samples {min_n} < {MIN_PAIRED_SAMPLES} required",
        )
    if spend_increased and not spend_review_ok:
        return dict(
            base_info,
            status="SPEND_REVIEW",
            reason=f"spend increased vs {ref_arm} ({arm_cost} vs {ref_cost} micro-USD) without recorded human review",
        )
    note = (
        f"spend increase reviewed by {spend_reviewer}"
        if spend_increased and spend_review_ok
        else f"spend <= {ref_arm}"
    )
    return dict(
        base_info,
        status="PASS",
        reason=f"overall verified rate {arm_rate:.3f} >= {min_rate:.2f}, no critical regressions, {note}",
    )


def _recommend_switches(
    *,
    simulation: bool,
    arm_gates: dict[str, list[Row]],
    accuracy_gates: dict[str, Row],
    isolation_failures: dict[str, dict[str, int]],
) -> dict[str, Row]:
    def _decide(
        switch: str,
        relevant_gates: list[Row],
        acc_gate: Row | None,
        iso_fail: dict[str, int],
        extra_note: str | None = None,
    ) -> Row:
        if simulation or not relevant_gates:
            return {
                "switch": switch,
                "recommendation": "keep off" if switch != "batching" else "keep opt-in",
                "reason": extra_note or "no live Mac qualification evidence",
            }
        if iso_fail:
            return {
                "switch": switch,
                "recommendation": "keep off",
                "reason": "zero-tolerance isolation failure: "
                + ", ".join(f"{k}={v}" for k, v in sorted(iso_fail.items())),
            }
        statuses = [g["status"] for g in relevant_gates]
        if acc_gate is not None:
            statuses.append(acc_gate["status"])
        if all(s == "PASS" for s in statuses):
            return {
                "switch": switch,
                "recommendation": "may be proposed to the owner",
                "reason": "every applicable gate passed with live evidence",
            }
        if "FAIL" in statuses:
            failed = [g["cohort"] for g in relevant_gates if g["status"] == "FAIL"]
            if acc_gate is not None and acc_gate["status"] == "FAIL":
                failed.append("accuracy_and_cost")
            return {
                "switch": switch,
                "recommendation": "keep opt-in" if switch == "batching" else "keep off",
                "reason": f"failed gate(s): {', '.join(failed)}",
            }
        if "SPEND_REVIEW" in statuses:
            return {
                "switch": switch,
                "recommendation": "keep opt-in",
                "reason": "spend increase requires recorded human review before proposal",
            }
        non_pass = sorted({s for s in statuses if s != "PASS"})
        return {
            "switch": switch,
            "recommendation": "keep opt-in" if switch == "batching" else "keep off",
            "reason": f"incomplete evidence ({', '.join(non_pass)})",
        }

    batch_gates = [g for g in arm_gates.get("scene_batching", []) if g["ref_arm"] == "baseline"]
    two_gates = arm_gates.get("two_tasks", [])
    bg_gates = [g for g in two_gates if g["gate"] in ("two_independent_jobs", "stop_and_isolation")]

    batching = _decide(
        "batching",
        batch_gates,
        accuracy_gates.get("scene_batching"),
        isolation_failures.get("scene_batching", {}),
    )
    batching["reason"] = f"{batching['reason']} ({BATCHING_NOTE})"
    return {
        "batching": batching,
        "cloud_voice": {
            "switch": "cloud_voice",
            "recommendation": "keep opt-in",
            "reason": CLOUD_VOICE_NOTE,
        },
        "background_work": _decide(
            "background_work",
            bg_gates,
            accuracy_gates.get("two_tasks"),
            isolation_failures.get("two_tasks", {}),
            extra_note="requires CU-04 background action proof and live two-task qualification"
            if simulation or not bg_gates
            else None,
        ),
        "concurrency": _decide(
            "concurrency",
            two_gates,
            accuracy_gates.get("two_tasks"),
            isolation_failures.get("two_tasks", {}),
        ),
    }


def _supporting_evidence(header: Mapping[str, Any] | None = None) -> list[Row]:
    items = [dict(entry) for entry in MANIFEST["supporting_evidence"]]
    if header and isinstance(header.get("supporting_evidence"), Sequence):
        for raw in header["supporting_evidence"]:
            if isinstance(raw, Mapping) and raw.get("id"):
                items.append(
                    {
                        "id": str(raw["id"]),
                        "kind": str(raw.get("kind", "simulation")),
                        "counts_as_live_mac": False,
                        "note": str(raw.get("note", "")),
                    }
                )
    return items


def missing_evidence_scorecard(*, reason: str = "missing live Mac fixture receipts") -> Row:
    """Deterministic BLOCKED report when no live receipts are supplied."""
    gates: list[Row] = []
    for cohort in MANIFEST["cohorts"]:
        for arm in COMPARE_ARMS:
            refs = ("baseline", "serial") if arm == "two_tasks" else ("baseline",)
            for ref in refs:
                gates.append(
                    {
                        "cohort": cohort["id"],
                        "gate": cohort["gate"],
                        "arm": arm,
                        "ref_arm": ref,
                        "status": "BLOCKED",
                        "reason": reason,
                        "paired_samples": 0,
                        "comparisons": {},
                    }
                )
    accuracy_gates = {
        arm: {
            "arm": arm,
            "ref_arm": "baseline",
            "status": "BLOCKED",
            "reason": reason,
            "spend_review_required": False,
            "spend_review_recorded": False,
        }
        for arm in COMPARE_ARMS
    }
    return {
        "format": FORMAT,
        "manifest_sha256": digest(MANIFEST),
        "status": "BLOCKED",
        "source": "none",
        "reason": reason,
        "builds": {
            "baseline": BASE_SHA,
            "scene_batching": BATCH_SHA,
            "serial": None,
            "two_tasks": None,
        },
        "environment": {},
        "cohorts": {},
        "gates": gates,
        "accuracy_and_cost": accuracy_gates,
        "isolation_failures": {},
        "four_read_only_experiment": {
            "enabled": False,
            "included_in_verdict": False,
            "cohorts": {},
        },
        "recommendations": {
            "batching": {
                "switch": "batching",
                "recommendation": "keep opt-in",
                "reason": f"{reason} ({BATCHING_NOTE})",
            },
            "cloud_voice": {
                "switch": "cloud_voice",
                "recommendation": "keep opt-in",
                "reason": CLOUD_VOICE_NOTE,
            },
            "background_work": {
                "switch": "background_work",
                "recommendation": "keep off",
                "reason": reason,
            },
            "concurrency": {
                "switch": "concurrency",
                "recommendation": "keep off",
                "reason": reason,
            },
        },
        "dropped_pairs": 0,
        "missing_live_runs": list(MANIFEST["missing_prerequisites"]),
        "supporting_evidence": _supporting_evidence(),
        "spend_review": {"recorded": False, "reviewer": None},
    }


def score(
    jobs: list[Row],
    receipts: list[Row],
    *,
    simulation: bool = False,
    header: Mapping[str, Any] | None = None,
    resamples: int = BOOTSTRAP_RESAMPLES,
    confidence: float = BOOTSTRAP_CONFIDENCE,
    seed: int = BOOTSTRAP_SEED,
) -> Row:
    """Validate receipts against scheduled jobs and produce per-cohort verdicts."""
    _check(len(jobs) > 0, "empty job list")
    _check(len(receipts) > 0, "empty receipt list")

    jobs_by_run: dict[str, Row] = {}
    expected_pairs: dict[str, set[str]] = defaultdict(set)
    for job in jobs:
        job_run = str(job["run"])
        _check(job_run not in jobs_by_run, f"duplicate job run id: {job_run}")
        jobs_by_run[job_run] = job
        if job["arm"] != OPTIONAL_ARM:
            expected_pairs[str(job["cohort"])].add(str(job["pair_id"]))

    seen_receipts: set[str] = set()
    measured_by_cohort_arm: dict[str, list[Row]] = defaultdict(list)
    measured_by_arm: dict[str, list[Row]] = defaultdict(list)
    four_ro_by_cohort: dict[str, list[Row]] = defaultdict(list)
    builds: dict[str, str] = {}
    candidate_build: str | None = None
    host: dict[str, Any] = {}
    routes_by_cohort: dict[str, dict[str, Any]] = {}
    audio_by_cohort: dict[str, str] = {}

    for row in receipts:
        _check(isinstance(row, dict), "receipt is not an object")
        run_id: Any = row.get("run")
        _check(
            isinstance(run_id, str) and run_id in jobs_by_run,
            f"unexpected receipt run id: {run_id}",
        )
        _check(run_id not in seen_receipts, f"duplicate receipt run id: {run_id}")
        seen_receipts.add(run_id)
        job = jobs_by_run[run_id]
        try:
            metric = measure(job, row, simulation=simulation)
            arm = str(job["arm"])
            build = str(row["build"])
            _check(builds.setdefault(arm, build) == build, "build changed within arm")
            if arm in CANDIDATE_ARMS:
                if candidate_build is None:
                    candidate_build = build
                else:
                    _check(build == candidate_build, "mixed candidate builds across arms")
            for key in HOST_FIELDS:
                val = row[key]
                _check(host.setdefault(key, val) == val, f"mixed host field: {key}")
            cohort_id = str(job["cohort"])
            route_cfg = {k: row[k] for k in ROUTE_FIELDS}
            _check(
                routes_by_cohort.setdefault(cohort_id, route_cfg) == route_cfg,
                f"mixed provider/model/cost within cohort {cohort_id}",
            )
            if job["input"] == "speech":
                clip = str(row["audio_sha256"])
                _check(audio_by_cohort.setdefault(cohort_id, clip) == clip, "audio mismatch")
            if arm == OPTIONAL_ARM:
                four_ro_by_cohort[cohort_id].append(metric)
            else:
                measured_by_cohort_arm[f"{cohort_id}/{arm}"].append(metric)
                measured_by_arm[arm].append(metric)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"{run_id}: invalid receipt ({exc})") from exc

    cohort_summaries = {
        key: _summarize_group(rows) for key, rows in sorted(measured_by_cohort_arm.items())
    }
    four_ro_summaries = {
        key: _summarize_group(rows) for key, rows in sorted(four_ro_by_cohort.items())
    }
    isolation_failures: dict[str, dict[str, int]] = {}
    for arm in CORE_ARMS:
        bad = _arm_isolation_failures(measured_by_arm.get(arm, []))
        if bad:
            isolation_failures[arm] = bad

    # Evaluate every gate for each non-baseline core arm (and two_tasks vs serial too).
    gates: list[Row] = []
    arm_gates: dict[str, list[Row]] = defaultdict(list)
    total_dropped_pairs = 0
    seen_dropped_keys: set[tuple[str, str, str]] = set()
    for cohort in MANIFEST["cohorts"]:
        cid = str(cohort["id"])
        if cid not in expected_pairs:
            continue
        pair_ids = sorted(expected_pairs[cid])
        for arm in COMPARE_ARMS:
            refs = ("baseline", "serial") if arm == "two_tasks" else ("baseline",)
            for ref in refs:
                ak = f"{cid}/{arm}"
                rk = f"{cid}/{ref}"
                gate_row = _evaluate_cohort_gate(
                    cohort_id=cid,
                    gate_type=str(cohort["gate"]),
                    arm=arm,
                    ref_arm=ref,
                    arm_summary=cohort_summaries.get(ak),
                    ref_summary=cohort_summaries.get(rk),
                    arm_rows=measured_by_cohort_arm.get(ak, []),
                    ref_rows=measured_by_cohort_arm.get(rk, []),
                    expected_pair_ids=pair_ids,
                    global_isolation_fail=isolation_failures.get(arm, {}),
                    simulation=simulation,
                    resamples=resamples,
                    confidence=confidence,
                    seed=seed,
                )
                gates.append(gate_row)
                arm_gates[arm].append(gate_row)
                if ref == "baseline":
                    dropped_key = (cid, arm, ref)
                    if dropped_key not in seen_dropped_keys:
                        seen_dropped_keys.add(dropped_key)
                        first_comp = next(iter(gate_row["comparisons"].values()), None)
                        if first_comp is not None:
                            total_dropped_pairs += int(first_comp["dropped_pairs"])

    spend_review_ok, spend_reviewer = _valid_spend_review(header)
    accuracy_gates = {
        arm: _evaluate_accuracy_and_cost(
            arm=arm,
            ref_arm="baseline",
            arm_rows=measured_by_arm.get(arm, []),
            ref_rows=measured_by_arm.get("baseline", []),
            cohort_summaries=cohort_summaries,
            global_isolation_fail=isolation_failures.get(arm, {}),
            spend_review_ok=spend_review_ok,
            spend_reviewer=spend_reviewer,
            simulation=simulation,
        )
        for arm in COMPARE_ARMS
    }

    recommendations = _recommend_switches(
        simulation=simulation,
        arm_gates=arm_gates,
        accuracy_gates=accuracy_gates,
        isolation_failures=isolation_failures,
    )

    all_statuses = [g["status"] for g in gates] + [g["status"] for g in accuracy_gates.values()]
    if simulation:
        overall_status = "BLOCKED"
        overall_reason = "synthetic simulation only — never qualifies any switch"
    elif "BLOCKED" in all_statuses:
        overall_status = "BLOCKED"
        overall_reason = "one or more gates are blocked on missing or invalid live evidence"
    elif "FAIL" in all_statuses:
        overall_status = "FAIL"
        overall_reason = "one or more qualification gates failed"
    elif "SPEND_REVIEW" in all_statuses:
        overall_status = "SPEND_REVIEW"
        overall_reason = "spend increased without recorded human review"
    elif "EXPLORATORY" in all_statuses:
        overall_status = "EXPLORATORY"
        overall_reason = f"fewer than {MIN_PAIRED_SAMPLES} paired samples in one or more cohorts"
    else:
        overall_status = "PASS"
        overall_reason = "every qualification gate passed with live evidence"

    return {
        "format": FORMAT,
        "manifest_sha256": digest(MANIFEST),
        "status": overall_status,
        "source": "simulation" if simulation else "mac_fixture",
        "reason": overall_reason,
        "builds": builds,
        "environment": host,
        "cohorts": cohort_summaries,
        "gates": gates,
        "accuracy_and_cost": accuracy_gates,
        "isolation_failures": isolation_failures,
        "four_read_only_experiment": {
            "enabled": bool(four_ro_summaries),
            "included_in_verdict": False,
            "cohorts": four_ro_summaries,
        },
        "recommendations": recommendations,
        "dropped_pairs": total_dropped_pairs,
        "missing_live_runs": []
        if not simulation and overall_status == "PASS"
        else list(MANIFEST["missing_prerequisites"]),
        "supporting_evidence": _supporting_evidence(header),
        "spend_review": {"recorded": spend_review_ok, "reviewer": spend_reviewer},
    }


def render_markdown(report: Row) -> str:
    """Render a deterministic Markdown summary of a scorecard report."""
    lines = [
        "# Parallel mode qualification scorecard (`deskagent.parallel.v1`)",
        "",
        f"- **Overall status:** `{report['status']}`",
        f"- **Source:** `{report['source']}`",
        f"- **Reason:** {report['reason']}",
        f"- **Manifest SHA-256:** `{report['manifest_sha256']}`",
        f"- **Dropped incomplete pairs:** `{report.get('dropped_pairs', 0)}`",
        f"- **Spend review recorded:** `{'yes (' + str(report['spend_review']['reviewer']) + ')' if report.get('spend_review', {}).get('recorded') else 'no'}`",
        "",
        "## Switch recommendations",
        "",
        "| Switch | Recommendation | Reason |",
        "| --- | --- | --- |",
    ]
    for name in SWITCH_NAMES:
        rec = report["recommendations"][name]
        lines.append(f"| `{name}` | `{rec['recommendation']}` | {rec['reason']} |")

    lines.extend(
        [
            "",
            "## Gate verdicts",
            "",
            "| Cohort | Arm | Reference | Paired n | Status | Reason |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
    )
    for gate in report["gates"]:
        lines.append(
            f"| `{gate['cohort']}` | `{gate['arm']}` | `{gate['ref_arm']}` | {gate['paired_samples']} | `{gate['status']}` | {gate['reason']} |"
        )

    lines.extend(
        [
            "",
            "## Accuracy and cost gate",
            "",
            "| Arm | Reference | Status | Reason |",
            "| --- | --- | --- | --- |",
        ]
    )
    for arm in COMPARE_ARMS:
        acc = report["accuracy_and_cost"][arm]
        lines.append(f"| `{arm}` | `{acc['ref_arm']}` | `{acc['status']}` | {acc['reason']} |")

    if report.get("cohorts"):
        lines.extend(
            [
                "",
                "## Cohort summary",
                "",
                "| Cohort/Arm | Attempts | Verified | First p50 ms | First p95 ms | All-attempt p95 ms | Turns | Cost (micro-USD) | USD/success |",
                "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for key, item in sorted(report["cohorts"].items()):
            f50 = "-" if item["first_ms"]["p50"] is None else f"{item['first_ms']['p50']:.1f}"
            f95 = "-" if item["first_ms"]["p95"] is None else f"{item['first_ms']['p95']:.1f}"
            a95 = (
                "-"
                if item["all_attempts_first_ms"]["p95"] is None
                else f"{item['all_attempts_first_ms']['p95']:.1f}"
            )
            ups = "-" if item["usd_per_success"] is None else f"{item['usd_per_success']:.6f}"
            lines.append(
                f"| `{key}` | {item['attempts']} | {item['verified']} | {f50} | {f95} | {a95} | {item['planner_turns_total']} | {item['cost_micro_usd']} | {ups} |"
            )

    lines.extend(
        [
            "",
            "## Missing live runs and prerequisites",
            "",
        ]
    )
    missing = report.get("missing_live_runs", [])
    if missing:
        for item in missing:
            lines.append(f"- {item}")
    else:
        lines.append("- None.")

    lines.extend(
        [
            "",
            "## Supporting evidence (never counted as live Mac samples)",
            "",
            "| ID | Kind | Counts as live Mac | Note |",
            "| --- | --- | --- | --- |",
        ]
    )
    for item in report.get("supporting_evidence", []):
        lines.append(
            f"| `{item['id']}` | `{item['kind']}` | `{'yes' if item.get('counts_as_live_mac') else 'no'}` | {item.get('note', '')} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--pairs", type=int, default=1)
    parser.add_argument("--cache", choices=("all", "warm", "cold"), default="all")
    parser.add_argument("--include-four-read-only", action="store_true")
    parser.add_argument("--resamples", type=int, default=BOOTSTRAP_RESAMPLES)
    parser.add_argument("--format", choices=("json", "markdown", "both"), default="json")
    parser.add_argument("--json-out", type=Path)
    parser.add_argument("--md-out", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--simulate", action="store_true")
    mode.add_argument("--evidence", type=Path)
    args = parser.parse_args(argv)
    if args.pairs < 1:
        parser.error("pairs must be positive")
    if args.plan:
        for job in schedule(
            args.seed,
            args.pairs,
            cache=args.cache,
            include_four_read_only=args.include_four_read_only,
        ):
            print(json.dumps(job))
        return 0
    try:
        if args.simulate:
            jobs = list(
                schedule(
                    args.seed,
                    args.pairs,
                    cache=args.cache,
                    include_four_read_only=args.include_four_read_only,
                )
            )
            receipts = [simulate(job) for job in jobs]
            result = score(
                jobs,
                receipts,
                simulation=True,
                resamples=args.resamples,
                confidence=BOOTSTRAP_CONFIDENCE,
                seed=BOOTSTRAP_SEED,
            )
        elif args.evidence:
            jobs = list(
                schedule(
                    args.seed,
                    args.pairs,
                    cache=args.cache,
                    include_four_read_only=args.include_four_read_only,
                )
            )
            header, receipts = load_receipts_jsonl(args.evidence)
            result = score(
                jobs,
                receipts,
                simulation=False,
                header=header,
                resamples=args.resamples,
                confidence=BOOTSTRAP_CONFIDENCE,
                seed=BOOTSTRAP_SEED,
            )
        else:
            result = missing_evidence_scorecard()
    except OSError:
        result = missing_evidence_scorecard(reason="cannot read live Mac fixture receipts")
    except ValueError as exc:
        result = missing_evidence_scorecard(reason=str(exc))

    md = render_markdown(result)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    if args.md_out:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(md, encoding="utf-8")

    if args.format == "markdown":
        print(md, end="")
    elif args.format == "both":
        print(json.dumps(result, indent=2))
        print()
        print(md, end="")
    else:
        print(json.dumps(result, indent=2))
    return 2 if result["status"] in ("BLOCKED", "FAIL", "SPEND_REVIEW") else 0


if __name__ == "__main__":
    raise SystemExit(main())
